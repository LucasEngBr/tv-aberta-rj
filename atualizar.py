"""Confere HLS. Nunca executa URLs ou playlists com ffmpeg."""

import os, re, subprocess, concurrent.futures as cf, json, ipaddress, socket, threading
from urllib.parse import urljoin, urlsplit
from collections import defaultdict
from pathlib import Path
from hashlib import sha256
from time import monotonic
from datetime import datetime, timezone
from functools import lru_cache


@lru_cache(maxsize=4000)
def resolve(host):
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            raise ValueError("IP")
        return []
    except ValueError:
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host):
            raise ValueError("host")
    ips = [a[4][0] for a in socket.getaddrinfo(host, 443, socket.AF_INET)]
    if not ips or not all(ipaddress.ip_address(i).is_global for i in ips):
        raise ValueError("DNS")
    return ips


def get(url, video=False):
    for _ in range(6):
        p = urlsplit(url)
        if (
            p.scheme not in ["http", "https"]
            or not p.hostname
            or p.username is not None
            or "\\" in url
            or re.search(r"[\x00-\x20\x7f]", url)
        ):
            raise ValueError("URL")
        ips = resolve(p.hostname)
        port = p.port or (443 if p.scheme == "https" else 80)
        if p.netloc.lower() != p.hostname + (":" + str(p.port) if p.port else ""):
            raise ValueError("URL")
        cmd = [
            "curl",
            "-q",
            "-sS",
            "-g",
            "--proto",
            "=http,https",
            "--connect-timeout",
            "5",
            "--max-time",
            "12",
            "--max-filesize",
            "12582912" if video else "1500000",
            "-w",
            "\n%{http_code} %{redirect_url}",
        ]
        if ips:
            cmd += ["--resolve", f"{p.hostname}:{port}:{ips[0]}"]
        r = subprocess.run(cmd + ["--", url], capture_output=True, timeout=16)
        if r.returncode:
            raise ValueError("curl" + str(r.returncode))
        data, status = r.stdout.rsplit(b"\n", 1)
        code, _, nexturl = status.decode().partition(" ")
        if code in ["200", "206"]:
            return url, data
        if nexturl and code.startswith("3"):
            url = nexturl
            continue
        raise ValueError("HTTP" + code)
    raise ValueError("redirect")


def read_hls(url):
    final, data = get(url)
    lines = [
        s.strip() for s in data.decode("utf-8-sig", "replace").splitlines() if s.strip()
    ]
    if not lines or lines[0] != "#EXTM3U":
        raise ValueError("sem HLS")
    return final, lines


def variants(lines):
    res = []
    for i, l in enumerate(lines[:-1]):
        if l.startswith("#EXT-X-STREAM-INF:") and not lines[i + 1].startswith("#"):
            h = re.search(r"RESOLUTION=\d+x(\d+)", l)
            b = re.search(r"\bBANDWIDTH=(\d+)", l)
            res.append((int(h[1]) if h else 0, int(b[1]) if b else 0, lines[i + 1]))
    return sorted(res, reverse=True)


def probe(data):
    # Analisa somente bytes MPEG-TS recebidos. Sem acesso externo pelo demuxer.
    if (
        not data
        or len(data) < 940
        or not any(all(data[i + j * 188] == 71 for j in range(4)) for i in range(188))
    ):
        return 0
    p = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-f",
            "mpegts",
            "-protocol_whitelist",
            "pipe",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=height",
            "-of",
            "csv=p=0",
            "pipe:0",
        ],
        input=data,
        capture_output=True,
        timeout=6,
    )
    return max([int(x) for x in re.findall(rb"\d+", p.stdout)] or [0])


def check(url):
    t = monotonic()
    out = {"nivel": 0, "altura": 0, "bps": 0, "estado": "sem HLS"}
    try:
        final, m = read_hls(url)
        v = variants(m)
        if v:
            out.update(nivel=1, altura=v[0][0], bps=v[0][1], estado="master")
        for h, b, u in (v[:2] if v else [(0, 0, "")]):
            try:
                f, a = read_hls(urljoin(final, u)) if u else (final, m)
                segs = [x for x in a if not x.startswith("#")]
                if not any(x.startswith("#EXTINF:") for x in a) or not segs:
                    continue
                if "#EXT-X-ENDLIST" in a:
                    continue
                if any(
                    s.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in s for s in a
                ):
                    continue
                out.update(nivel=2, altura=h, bps=b, estado="midia")
                _, data = get(urljoin(f, segs[-2] if len(segs) > 1 else segs[0]), True)
                altura = probe(data)
                if altura:
                    out.update(nivel=3, altura=altura, estado="video")
                elif len(data) > 8192 and b"moof" in data and b"mdat" in data:
                    out.update(estado="fragmento")
                break
            except Exception as e:
                out["erro"] = str(e)[:22]
                if out["nivel"] >= 2:
                    break
    except Exception as e:
        out["estado"] = str(e)[:24]
    out["ms"] = round((monotonic() - t) * 1000)
    return out


def run(urls, workers=14):
    file = Path("cache/testes.jsonl")
    memo = (
        {v["key"]: v for v in map(json.loads, file.read_text().splitlines())}
        if file.exists()
        else {}
    )
    key = lambda u: sha256(u.encode()).hexdigest()
    todo = list(dict.fromkeys(u for u in urls if key(u) not in memo))
    slots = defaultdict(lambda: threading.Semaphore(3))

    def test(u):
        with slots[urlsplit(u).hostname]:
            return {"key": key(u), **check(u)}

    with cf.ThreadPoolExecutor(workers) as pool, file.open("a") as f:
        for i, job in enumerate(cf.as_completed([pool.submit(test, u) for u in todo])):
            v = job.result()
            memo[v["key"]] = v
            print(json.dumps(v), file=f, flush=True)
            if i % 100 == 0:
                print(i + 1, "/", len(todo), flush=True)
    return {u: memo[key(u)] for u in urls}


"""Gera lista M3U brasileira e relatório de testes."""

import re, json, unicodedata, random, os, subprocess, sys
from collections import Counter, defaultdict
from pathlib import Path
from datetime import datetime, timezone, timedelta
import concurrent.futures as cf
from urllib.parse import urlsplit

FONTES = {
    "RJ": "https://iptv-org.github.io/iptv/subdivisions/br-rj.m3u",
    "Marica": "https://iptv-org.github.io/iptv/cities/brmrc.m3u",
    "Brasil": "https://iptv-org.github.io/iptv/countries/br.m3u",
    "CatTV": "https://raw.githubusercontent.com/SamuelSantos-R/cattv-playlist/main/playlist/br.m3u",
    "IPTVcom": "https://raw.githubusercontent.com/iptv-com/iptv/main/lists/brazil.m3u",
    "FTA": "https://raw.githubusercontent.com/joaoguidugli/FTA-IPTV-Brasil/master/playlist.m3u8",
    "FreeTV": "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8",
    "Pluto": "https://raw.githubusercontent.com/BuddyChewChew/pluto/refs/heads/main/pluto_br.m3u",
    "FAST": "https://raw.githubusercontent.com/josemtocco/m3u-fast-br/main/playlists/lista.m3u",
    "Updater": "https://raw.githubusercontent.com/josemtocco/iptv-br-updater/main/playlists/canais_br_estaveis.m3u",
    "TVBR": "https://raw.githubusercontent.com/josemtocco/tv-brasil-m3u/main/tv-brasil.m3u",
    "Base": "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/br.m3u",
}


def baixar(item):
    nome, url = item
    arq = Path("cache", nome)
    r = subprocess.run(
        [
            "curl",
            "-q",
            "-fsSL",
            "--proto",
            "=https",
            "--max-filesize",
            "8000000",
            "--max-time",
            "35",
            "--retry",
            "1",
            url,
        ],
        capture_output=True,
    )
    if r.returncode == 0 and b"#EXTM3U" in r.stdout[:64]:
        arq.write_bytes(r.stdout)
    else:
        print("Fonte indisponível:", nome)


def slug(s):
    return re.sub(
        "[^a-z0-9]",
        "",
        unicodedata.normalize("NFKD", s.casefold())
        .encode("ascii", "ignore")
        .decode()
        .replace("+", "mais"),
    )


def limpar(s):
    s = re.sub(r"(?i)(?:\s+(?:alt|alternativo|H26[45]))+\s*$", "", s)
    s = re.sub(r"\[[^]]*\]|\(\d{3,4}[pi]\)|Ⓨ", "", s, flags=re.I)
    s = re.sub(r"\s+(?:FULL HD|HD|SD|FHD|4K|UHD|\d{3,4}P)$", "", s.strip(), flags=re.I)
    return " ".join(s.replace('"', "").split())[:95]


NOMES = {
    "tvmaismarica": "TV Mais Maricá",
    "redecntriodejaneiro": "Rede CNT Rio",
    "cntrio": "Rede CNT Rio",
    "recordtvrio": "Record Rio",
    "tvpetropolis": "TV Petrópolis",
    "tvcrio": "TVC-Rio",
    "plenatv": "Plena TV",
    "tvzoom": "TV Zoom",
    "j3newstv": "J3NEWS TV",
    "cabofriotv": "Cabo Frio TV",
    "diariotvteresopolis": "Diário TV Teresópolis",
    "band": "Band",
    "bandeirantes": "Band",
    "redetv": "RedeTV!",
    "recordtv": "Record",
    "globo": "Rede Globo",
    "tvglobo": "Rede Globo",
    "sbt": "SBT Nacional",
    "recordnews": "Record News",
    "sbtnews": "SBT News",
    "tvbrasil": "TV Brasil",
    "tvbrasilhd": "TV Brasil",
    "tvcultura": "TV Cultura",
    "culturatv": "TV Cultura",
    "cnn": "CNN Brasil",
    "redevida": "Rede Vida",
    "tvredevida": "Rede Vida",
    "jovempan": "Jovem Pan News",
    "jpnews": "Jovem Pan News",
    "tvaparecida": "TV Aparecida",
    "aparecida": "TV Aparecida",
    "tvsenado": "TV Senado",
    "tvjustica": "TV Justiça",
    "tvcamara": "TV Câmara",
    "tvratimbum": "TV Rá Tim Bum",
    "redetvpr": "RedeTV! Paraná",
    "recordtvmt": "Record MT",
    "recordtvmt2": "Record MT",
    "tvcariocainternacional": "TV Carioca Internacional",
    "novariotv": "Nova Rio TV",
    "tvcidadedepetropolis": "TV Cidade de Petrópolis",
    "plutotvrecordnews": "Record News",
    "plutotvsbtnews": "SBT News",
    "canalredevida": "Rede Vida",
    "recordtvsaopaulo": "Record São Paulo",
}
NOMES.update(
    {
        "worldpokertouremportuguese": "World Poker Tour em português",
        "worldpokertourportuguese": "World Poker Tour em português",
        "tvtropicalrecord": "TV Tropical (Record RN)",
        "filmplustv": "Film Plus",
        "tvflow": "Flow TV",
        "tvmaismarica": "TV Mais Maricá",
        "j3news": "J3NEWS TV",
        "tvpetropolisrj": "TV Petrópolis",
    }
)
RJ = "tvmaismarica globorio tvgloborio sbtrio recordrio bandrio redecntrio tvcrio j3newstv cbnrio cabofriotv tvzoom plenatv tvpetropolis diariotvteresopolis tvcariocainternacional novariotv tvlagos tvniteroi intertvrj intertvaserramar intertvaltomar tvuniversitarianiteroi".split()
REDES = "redeglobo sbtnacional record band redetv tvbrasil tvcultura gazeta tvgazeta redemais redemaisfamilia redevida tvaparecida redemundial recordnews sbtnews cnnbrasil jovempannews tvsenado tvcamara tvjustica".split()
BLOQ = r"^(?:lifetime|sonymovies|dreamworkschannel|tooncast|nickonline|curta$|tvratimbum|woohoo$|hbo|espn|sportv|telecine|premiere|bandnews$|bandsports|cinemax|globonews|multishow|combate|cartoonnetwork|cartoonito|gnt$|gloob$|gloobinho|megapix|canaloff|universalchannel|studiouniversal|warnerchannel|sonychannel|axn|discovery|historychannel|tnt|adultswim|comedycentralbrasil|nickjr|animalplanet|nickelodeon|paramountnetwork|fxbrasil|spacebrasil|syfy|disneychannel|tlcbrasil|natgeo|playboy|sexyhot|xxx|adulto|radio)"
CATS = {
    "news": "Notícias",
    "noticias": "Notícias",
    "sports": "Esportes",
    "esportes": "Esportes",
    "music": "Música",
    "musica": "Música",
    "kids": "Infantil",
    "infantil": "Infantil",
    "animation": "Infantil",
    "education": "Educação e cultura",
    "culture": "Educação e cultura",
    "documentary": "Educação e cultura",
    "religious": "Religião",
    "religioso": "Religião",
    "legislative": "Públicos",
    "legislativo": "Públicos",
    "movies": "Filmes e séries",
    "series": "Filmes e séries",
    "filmes": "Filmes e séries",
    "entertainment": "Entretenimento",
    "shop": "Compras",
    "business": "Notícias",
}


def ler(n):
    f = Path("cache", n)
    if not f.exists():
        return
    try:
        s = f.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        s = f.read_text(encoding="latin1")
    a = None
    for l in s.splitlines():
        l = l.strip()
        if l.startswith("#EXTINF:"):
            a = dict(re.findall(r'([\w-]+)="([^"]*)"', l))
            nome = limpar(re.sub(r'"[^"]*"', "", l).partition(",")[2])
            continue
        if not a or not l or l.startswith("#"):
            continue
        attr = a
        a = None
        if n == "FreeTV" and attr.get("tvg-country") != "BR":
            continue
        if not nome:
            continue
        nome = re.sub(r"^\d{2,5} +(?=[A-Za-z])", "", nome)
        nome = re.sub(
            r"(?i)(?:\s+(?:alt|alternativo|H26[45]|\((?:BR|Brazil|NR)\)|Substituto LG|HD|SD|FHD))+$",
            "",
            nome,
        ).strip()
        if not slug(nome):
            continue
        nome = NOMES.get(slug(nome), nome)
        if "tv_morena_dorados" in l:
            nome = "TV Morena (Globo) • Dourados"
        grupo = attr.get("group-title", "").split(";")[0]
        if grupo == "TV Brasil" and n == "TVBR":
            grupo = "Entretenimento"
        if slug(grupo) in ["adult", "adulto", "radios", "radio", "xxx"] or re.search(
            BLOQ, slug(nome)
        ):
            continue
        logo = attr.get("tvg-logo", "")
        if not re.fullmatch(r'https://[a-zA-Z0-9.-]+/[^\s"<>]+', logo) or re.search(
            r"(?i)(?:token|jwt|key|deviceid)=", logo
        ):
            logo = ""
        codigo = attr.get("tvg-id", "").split("@")[0].split("(")[0].strip()
        if not re.fullmatch(r"[\w.-]{3,90}", codigo):
            codigo = ""
        yield {
            "nome": nome,
            "id": codigo,
            "logo": logo,
            "grupo": grupo,
            "fonte": n,
            "u": l,
        }


def permitido(u):
    return (
        u.startswith(("https://", "http://"))
        and ".m3u8" in u.lower()
        and len(u) < 800
        and "hplay.tv" not in u
        and not re.search(r"/live/[^/]+/[^/]+/\d+\.m3u8", u)
        and not re.search(
            r'(?i)(?:token|jwt|sessionid|api_key|password|deviceid|advertisingid|ip|did|signature|auth|key)=|[\s"<>|\\]|tinyurl\.com',
            u,
        )
    )


def preparar():
    dados = [x for n in FONTES for x in ler(n)]
    # Recupera metadados dos catálogos FAST quando há endereço público para o mesmo canal.
    metadados = {
        x["id"]: x for x in dados if x["fonte"] in ("Pluto", "FAST") and x["id"]
    }
    rj = set(RJ) | {slug(x["nome"]) for x in dados if x["fonte"] in ("RJ", "Marica")}
    porurl = defaultdict(list)
    for x in dados:
        if permitido(x["u"]):
            porurl[x["u"]].append(x)
    out = []
    for url, linhas in porurl.items():
        x = linhas[0].copy()
        t = re.search(r"plu-([0-9a-f]{24})", url)
        if t and t[1] in metadados:
            meta = metadados[t[1]]
            if meta["logo"]:
                x["logo"] = meta["logo"]
            x["grupo"] = "Pluto TV"
        x["logo"] = x["logo"] or next((i["logo"] for i in linhas if i["logo"]), "")
        x["rj"] = any(
            slug(y["nome"]) in rj
            or re.search(
                r"\b(?:RJ|Rio de Janeiro|Maricá|Teresópolis|Niterói|Petrópolis)\b",
                y["nome"],
                re.I,
            )
            for y in linhas
        )
        x["nomes"] = {slug(i["nome"]) for i in linhas if slug(i["nome"])}
        x["ids"] = {
            i["id"].lower()
            for i in linhas
            if i["id"].lower().endswith(".br") and i["fonte"] not in ("FTA", "TVBR")
        }
        out.append(x)
    return out


def qualidade(x):
    return (
        int(x["rj"]),
        x["altura"],
        x["bps"],
        x["u"].startswith("https"),
        bool(x["logo"]),
        -len(x["u"]),
    )


def selecionar(dados):
    # União transitiva por nome, identificador e caminho equivalente.
    pai = {}

    def raiz(k):
        while k != pai.setdefault(k, k):
            pai[k] = pai[pai[k]]
            k = pai[k]
        return k

    for i, x in enumerate(dados):
        p = urlsplit(x["u"])
        path = re.sub(r"/(?:chunklist|playlist|index|master)\.m3u8$", "/", p.path)
        link = p.netloc.replace("cdn.live.br1.jmvstream", "cdn.jmvstream") + path
        if path == "/" or p.query:
            link += p.query
        for k in (
            ["nome:" + s for s in x["nomes"]]
            + ["id:" + s for s in x["ids"]]
            + ["url:" + link]
        ):
            pai[raiz(k)] = raiz(i)
    gs = defaultdict(list)
    for i, x in enumerate(dados):
        gs[raiz(i)].append(x)
    lista = []
    for opcoes in gs.values():
        x = max(opcoes, key=qualidade).copy()
        for key in ("id", "logo"):
            x[key] = x[key] or next((o[key] for o in opcoes if o[key]), "")
        slugn = slug(x["nome"])
        if x["rj"]:
            grp = "01 • Rio de Janeiro"
        elif slugn in REDES:
            grp = "02 • Brasil"
        elif x["grupo"] == "Pluto TV" or "jmp2.uk/plu-" in x["u"]:
            grp = "05 • Pluto TV"
        elif x["fonte"] == "FAST":
            grp = "06 • Runtime"
        else:
            cat = CATS.get(slug(x["grupo"]))
            grp = "04 • " + cat if cat else "03 • TV aberta e regionais"
        x["categoria"] = grp
        order = RJ if x["rj"] else REDES
        x["ordem"] = (grp, order.index(slugn) if slugn in order else 999, slugn)
        lista.append(x)
    return sorted(lista, key=lambda x: x["ordem"])


def render(lista):
    linhas = ["#EXTM3U"]
    usados = set()
    for i, x in enumerate(lista, 1):
        nome = x["nome"]
        canal = x["id"]
        if not canal or canal.lower() in usados:
            canal = "tv." + slug(nome)
        usados.add(canal.lower())
        linhas.append(
            f'#EXTINF:-1 tvg-chno="{i}" tvg-id="{canal}" tvg-name="{nome}" tvg-logo="{x["logo"]}" group-title="{x["categoria"]}",{nome}'
        )
        linhas.append(x["u"])
    return "\n".join(linhas) + "\n"


def salvar(dados):
    videos = [x for x in dados if x["nivel"] == 3 and x["altura"] > 0]
    lista = selecionar(videos)
    arq = Path("canais.m3u")
    anterior = arq.read_text().count("#EXTINF:") if arq.exists() else 0
    if len(lista) < max(10, anterior * 0.55) or not any(x["rj"] for x in lista):
        raise RuntimeError(
            "Queda brusca ou nenhum canal do RJ. Lista anterior preservada."
        )
    assert (
        len({slug(x["nome"]) for x in lista})
        == len({x["u"] for x in lista})
        == len(lista)
    )
    assert all(permitido(x["u"]) for x in lista)
    relogio = datetime.now(timezone(timedelta(hours=-3))).strftime("%d/%m/%Y às %Hh%M")
    resumo = f"{len(lista)} canais, {sum(x['rj'] for x in lista)} do RJ, {sum(x['altura']>=1080 for x in lista)} em 1080p ou mais."
    print(resumo)
    texto = f"""# TV aberta • Rio de Janeiro e Brasil

{resumo} Última seleção em {relogio} (Brasília).

## Usar na TV

Cole o endereço abaixo no campo de lista M3U por URL do seu aplicativo. Ative a atualização da lista ao abrir o aplicativo ou a cada seis horas.

```text
https://raw.githubusercontent.com/LucasEngBr/tv-aberta-rj/main/canais.m3u
```

## Seleção

Foram testados {len(dados)} endereços HLS distintos. O ffprobe identificou uma faixa de vídeo em {len(videos)} deles. A seleção retirou {len(videos)-len(lista)} alternativas repetidas com vídeo.

Primeiro vêm as emissoras identificadas como regionais do RJ nas fontes ou pelo nome. Depois, as redes nacionais e as demais emissoras. Afiliadas diferentes podem ter programação própria. Entre sinais equivalentes, a maior altura de vídeo tem prioridade, seguida pela taxa de bits anunciada. O player pode adaptar a resolução durante a reprodução.

O teste consulta a playlist e examina uma amostra MPEG-TS. Não mede estabilidade, não confirma a identidade do programa e pode descartar transmissões válidas fora da região do teste. Sem hospedagem de vídeo. A disponibilidade e os direitos pertencem às respectivas emissoras. Não há guia XMLTV incluído.

[Execuções automáticas](https://github.com/LucasEngBr/tv-aberta-rj/actions) • [Lista de reprodução](canais.m3u)

## Canais

| Nº | Emissora | Grupo | Altura medida |
|---:|---|---|---:|
"""
    for i, x in enumerate(lista, 1):
        # Não inserir HTML, links ou menções das fontes na documentação.
        nome = re.sub(r"[^\w .ãàáéíóúç()!+&/-]", "", x["nome"])
        texto += f"| {i} | {nome} | {x['categoria']} | {x['altura']} px |\n"
    texto += "\n## Fontes consultadas\n\n"
    for n, url in FONTES.items():
        status = "lida" if Path("cache", n).exists() else "indisponível"
        texto += f"- [{n}]({url}) ({status})\n"
    texto += "\nAs fontes podem compartilhar os mesmos sinais. Os catálogos Pluto e FAST também são usados para identificação de canais. URLs com tokens pessoais, links encurtados e entradas sem HLS direto são filtrados.\n"
    arq.write_text(render(lista), encoding="utf8")
    Path("README.md").write_text(texto, encoding="utf8")


if __name__ == "__main__":
    Path("cache").mkdir(exist_ok=True)
    if "--cache" not in sys.argv:
        for n in list(FONTES) + ["testes.jsonl"]:
            Path("cache", n).unlink(missing_ok=True)
        with cf.ThreadPoolExecutor(5) as pool:
            list(pool.map(baixar, FONTES.items()))
    dados = preparar()
    random.Random(13).shuffle(dados)
    dados.sort(key=lambda x: not x["rj"])
    resultados = run([x["u"] for x in dados], 18)
    for x in dados:
        x.update(resultados[x["u"]])
    repetir = [
        x
        for x in dados
        if (x["rj"] or slug(x["nome"]) in REDES)
        and x["nivel"] < 3
        and x["estado"] not in ("HTTP404", "HTTP403")
    ]
    with cf.ThreadPoolExecutor(5) as pool:
        for x, r in zip(repetir, pool.map(check, [x["u"] for x in repetir])):
            if r["nivel"] > x["nivel"]:
                x.update(r)
    salvar(dados)
