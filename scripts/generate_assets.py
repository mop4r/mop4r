#!/usr/bin/env python3
"""Gera os SVGs (tema escuro e claro) do README do perfil mop4r.

Linguagem visual de terminal, como a abertura do Claude Code e do Codex no CLI: monoespaçada, caixa de cantos
arredondados, letreiro em blocos com sombra, barras e mapa de atividade feitos de células de caractere. Uma cor de
destaque só (âmbar de terminal) sobre o fundo do próprio GitHub.

Só biblioteca padrão. Com GITHUB_TOKEN no ambiente, consulta a API GraphQL do GitHub (HTTPS fixo, TLS verificado,
prazo e limite de tamanho) para os números reais; sem ele, usa valores padrão.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import html
import http.client
import json
import os
from pathlib import Path
import ssl
import textwrap

GITHUB_USER = "mop4r"
GITHUB_API_HOST = "api.github.com"
GRAPHQL_PATH = "/graphql"
HTTP_TIMEOUT_S = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024

MONO = "ui-monospace, 'SF Mono', 'Cascadia Code', 'JetBrains Mono', Consolas, 'DejaVu Sans Mono', Menlo, monospace"
LARGURA_CARACTERE = 0.6   # largura de um caractere monoespaçado, em fração do tamanho da fonte

THEMES: dict[str, dict] = {
    "dark": {
        "bg": "#0D1117",
        "border": "#30363D",
        "text": "#E6EDF3",
        "muted": "#8B949E",
        "faint": "#30363D",
        "accent": "#E3B341",
        "shadow": "#3D2F0F",
        "cells": ("#161B22", "#3B2F12", "#6E5418", "#A77F1F", "#E3B341"),
    },
    "light": {
        "bg": "#FFFFFF",
        "border": "#D0D7DE",
        "text": "#1F2328",
        "muted": "#59636E",
        "faint": "#D8DEE4",
        "accent": "#9A6700",
        "shadow": "#F1E2BC",
        "cells": ("#EFF2F5", "#F3E2B5", "#E2BC5C", "#BE8A1C", "#8A5C00"),
    },
}

GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    createdAt
    followers { totalCount }
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
    repositories(first: 100, privacy: PUBLIC, isFork: false) {
      totalCount
      nodes {
        name
        stargazerCount
        languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
          edges {
            size
            node { name color }
          }
        }
      }
    }
  }
}
"""

MESES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class ProfileStats:
    login: str
    since_year: int
    public_repos: int
    total_stars: int
    followers: int
    total_contributions: int
    languages: tuple[tuple[str, float, str], ...]
    monthly_counts: tuple[tuple[str, int], ...]
    # ((data ISO, contagem), ...) de cada semana do calendário, domingo primeiro: o mapa de atividade
    weeks: tuple[tuple[tuple[str, int], ...], ...] = field(default=())


@dataclass(frozen=True)
class Projeto:
    nome: str
    linguagem: str
    descricao: str
    fatos: str


PROJETOS = (
    Projeto("tagteam", "python",
            "One conversation across five AIs. Hit a usage limit, tag out, and the next AI continues the same chat "
            "with a handoff note.",
            "claude code  gemini  grok  codex  grok build"),
    Projeto("claude-hivemind", "python",
            "The same Claude Code on every PC: conversations, memories and skills synced through a private Git "
            "repository.",
            "windows  macos  linux  three-way sync"),
    Projeto("tvbox-rk3228a-armbian", "shell",
            "Armbian on an RK3228A TV box: eMMC install from SD, HDMI black-screen fix, DDR at 660 MHz, Pi-hole with "
            "Unbound DoT.",
            "rockchip rk3228a  r29_5g_lp3  debian trixie"),
    Projeto("aquarius-gps-connect-linux", "c",
            "Debian 13 on an Allwinner A10 car GPS: a RetroArch handheld and an XFCE tablet, booted from microSD.",
            "allwinner a10  sun4i  u-boot  retroarch"),
)

# Letreiro em blocos: cada glifo tem 5 colunas e 8 linhas ("#" = bloco). Minúsculo, como o login.
GLIFOS = {
    "m": ("     ", "     ", "#### ", "# # #", "# # #", "# # #", "# # #", "     "),
    "o": ("     ", "     ", " ### ", "#   #", "#   #", "#   #", " ### ", "     "),
    "p": ("     ", "     ", "#### ", "#   #", "#   #", "#### ", "#    ", "#    "),
    "4": ("   # ", "  ## ", " # # ", "#  # ", "#####", "   # ", "   # ", "     "),
    "r": ("     ", "     ", "# ## ", "##  #", "#    ", "#    ", "#    ", "     "),
}


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


# ---- dados ---------------------------------------------------------------------------------------------

def aggregate_monthly(weeks: list[dict]) -> tuple[tuple[str, int], ...]:
    """Contribuições por mês (YYYY-MM), os últimos 12 meses, com o nome curto do mês."""
    by_month: dict[str, int] = {}
    for week in weeks:
        for day in week.get("contributionDays", []):
            date_str = str(day.get("date", ""))
            if len(date_str) >= 7:
                ym = date_str[:7]
                count = max(0, int(day.get("contributionCount", 0) or 0))
                by_month[ym] = by_month.get(ym, 0) + count
    out: list[tuple[str, int]] = []
    for ym, total in sorted(by_month.items())[-12:]:
        try:
            m_idx = int(ym.split("-")[1]) - 1
            label = MESES[m_idx] if 0 <= m_idx < 12 else ym[5:7]
        except (ValueError, IndexError):
            label = ym[5:7]
        out.append((label, total))
    return tuple(out)


def aggregate_weeks(weeks: list[dict]) -> tuple[tuple[tuple[str, int], ...], ...]:
    """As semanas do calendário como ((data, contagem), ...), só com datas no formato ISO; no máximo 53."""
    out = []
    for week in weeks[-53:]:
        dias = []
        for day in week.get("contributionDays", [])[:7]:
            d = str(day.get("date", ""))[:10]
            try:
                date.fromisoformat(d)
            except ValueError:
                continue
            dias.append((d, max(0, int(day.get("contributionCount", 0) or 0))))
        if dias:
            out.append(tuple(dias))
    return tuple(out)


def aggregate_languages(repo_nodes: list[dict]) -> tuple[tuple[str, float, str], ...]:
    """Distribuição percentual das 5 linguagens com mais bytes nos repositórios públicos."""
    totals: dict[str, int] = {}
    colors: dict[str, str] = {}
    for repo in repo_nodes:
        edges = (repo.get("languages") or {}).get("edges") or []
        for edge in edges:
            size = max(0, int(edge.get("size", 0) or 0))
            node = edge.get("node") or {}
            name = str(node.get("name", "")).strip()
            if not name or size <= 0:
                continue
            totals[name] = totals.get(name, 0) + size
            if name not in colors:
                color = str(node.get("color") or "#8B949E")
                colors[name] = color if color.startswith("#") and len(color) in (4, 7) else "#8B949E"
    grand = sum(totals.values())
    if grand <= 0:
        return (("Python", 40.0, "#3572A5"), ("C", 35.0, "#555555"), ("Shell", 25.0, "#89E051"))
    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:5]
    return tuple((name, round((size / grand) * 100.0, 1), colors[name]) for name, size in ranked)


def parse_graphql_stats(payload: dict, login: str = GITHUB_USER) -> ProfileStats:
    user = (payload.get("data") or {}).get("user")
    if not isinstance(user, dict):
        raise ValueError("Resposta GraphQL sem objeto 'user'")
    created = str(user.get("createdAt") or "2018-01-01")
    since_year = int(created[:4]) if len(created) >= 4 and created[:4].isdigit() else 2018
    followers = max(0, int(((user.get("followers") or {}).get("totalCount")) or 0))

    cal = (user.get("contributionsCollection") or {}).get("contributionCalendar") or {}
    total_contrib = max(0, int(cal.get("totalContributions") or 0))
    weeks_raw = cal.get("weeks") or []

    repos = user.get("repositories") or {}
    nodes = repos.get("nodes") or []
    return ProfileStats(
        login=login,
        since_year=since_year,
        public_repos=max(0, int(repos.get("totalCount") or len(nodes))),
        total_stars=sum(max(0, int(n.get("stargazerCount") or 0)) for n in nodes),
        followers=followers,
        total_contributions=total_contrib,
        languages=aggregate_languages(nodes),
        monthly_counts=aggregate_monthly(weeks_raw),
        weeks=aggregate_weeks(weeks_raw),
    )


def fetch_github_stats(login: str, token: str) -> ProfileStats:
    """Consulta estatísticas reais via GitHub GraphQL API (HTTPS fixo, TLS verificado, prazo)."""
    body = json.dumps({"query": GRAPHQL_QUERY, "variables": {"login": login}}).encode("utf-8")
    conn = http.client.HTTPSConnection(  # nosemgrep: python.lang.security.audit.httpsconnection-detected.httpsconnection-detected (ssl.create_default_context() verifica TLS e o host)
        GITHUB_API_HOST,
        timeout=HTTP_TIMEOUT_S,
        context=ssl.create_default_context(),
    )
    try:
        conn.request("POST", GRAPHQL_PATH, body=body, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "mop4r-profile-generator/2.0",
        })
        resp = conn.getresponse()
        if resp.status != 200:
            raise ValueError(f"GitHub GraphQL retornou HTTP {resp.status}")
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
    finally:
        conn.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Resposta GraphQL excedeu o limite esperado")
    parsed = json.loads(raw.decode("utf-8"))
    if parsed.get("errors"):
        raise ValueError(f"GraphQL retornou erro: {parsed['errors'][0].get('message', 'desconhecido')}")
    return parse_graphql_stats(parsed, login=login)


# ---- primitivas ----------------------------------------------------------------------------------------

def texto(x, y, s, t, cor="text", tam=15, peso=400, anchor="start", extra=""):
    fill = t[cor] if cor in t else cor
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-family="{MONO}" font-size="{tam}" font-weight="{peso}" '
            f'fill="{fill}" text-anchor="{anchor}" xml:space="preserve"{extra}>{esc(s)}</text>')


def moldura(w, h, t, titulo=None):
    """Caixa de cantos arredondados; com titulo, ele corta a borda de cima como num painel de terminal."""
    topo = 10 if titulo else 1   # com titulo, a borda desce para o titulo caber em cima dela
    out = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{t["bg"]}"/>',
           f'<rect x="1" y="{topo}" width="{w - 2}" height="{h - topo - 1}" rx="12" fill="none" stroke="{t["border"]}" stroke-width="1.5"/>']
    if titulo:
        largura = len(titulo) * 14 * LARGURA_CARACTERE + 16
        out.append(f'<rect x="28" y="{topo - 4}" width="{largura:.1f}" height="8" fill="{t["bg"]}"/>')
        out.append(texto(36, topo + 5, titulo, t, "muted", 14))
    return "".join(out)


def svg(w, h, corpo, titulo, descricao):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
            f'aria-labelledby="t d"><title id="t">{esc(titulo)}</title><desc id="d">{esc(descricao)}</desc>'
            f'{corpo}</svg>\n')


def letreiro(palavra, x0, y0, t, cel=12, vao=2, sombra=4):
    """Blocos do letreiro, primeiro a sombra deslocada e depois a face, como a fonte ANSI Shadow do terminal."""
    passo = cel + vao
    faces, sombras = [], []
    x = x0
    for ch in palavra:
        glifo = GLIFOS.get(ch)
        if glifo is None:
            x += 3 * passo
            continue
        for lin, linha in enumerate(glifo):
            for col, c in enumerate(linha):
                if c == "#":
                    px, py = x + col * passo, y0 + lin * passo
                    sombras.append(f'<rect x="{px + sombra}" y="{py + sombra}" width="{cel}" height="{cel}" fill="{t["shadow"]}"/>')
                    faces.append(f'<rect x="{px}" y="{py}" width="{cel}" height="{cel}" fill="{t["text"]}"/>')
        x += 6 * passo
    return "".join(sombras + faces), x - passo


# ---- peças ---------------------------------------------------------------------------------------------

def render_hero_svg(theme_name: str, stats: ProfileStats) -> str:
    t = THEMES[theme_name]
    w, h = 1200, 300
    c = [moldura(w, h, t)]
    c.append(texto(36, 47, "✻", t, "accent", 20))
    c.append(texto(64, 46, stats.login, t, "text", 18, 700))
    c.append(texto(w - 36, 46, f"github.com/{stats.login}", t, "muted", 16, anchor="end"))
    blocos, _fim = letreiro(stats.login.lower() if set(stats.login.lower()) <= set(GLIFOS) else "mop4r", 44, 76, t)
    c.append(blocos)
    chave_x, valor_x, y = 540, 640, 102
    for chave, valor in (("model", "human, pair-programming with Claude Code"),
                         ("focus", "ARM boards, firmware, local AI agents"),
                         ("os", "Windows 11, WSL2, Debian, Armbian"),
                         ("since", f"{stats.since_year} on GitHub")):
        c.append(texto(chave_x, y, chave, t, "muted", 17))
        c.append(texto(valor_x, y, valor, t, "text", 17))
        y += 32
    c.append(f'<line x1="36" y1="226" x2="{w - 36}" y2="226" stroke="{t["faint"]}" stroke-width="1"/>')
    c.append(texto(36, 264, ">", t, "accent", 18, 700))
    c.append(texto(62, 264, "porting Linux to hardware that shipped without it, and building tools that let "
                            "AIs share one memory", t, "text", 17))
    return svg(w, h, "".join(c), f"{stats.login}: embedded Linux, hardware and AI tooling",
               "Terminal-style header with the handle in block letters and a short status of what this profile works on.")


def nivel(contagem, limites):
    if contagem <= 0:
        return 0
    for i, lim in enumerate(limites, 1):
        if contagem <= lim:
            return i
    return 4


def limites_de_nivel(contagens):
    """Quartis das contagens maiores que zero: quatro tons de atividade, como o gráfico do GitHub."""
    positivos = sorted(x for x in contagens if x > 0)
    if not positivos:
        return (1, 2, 3)
    q = [positivos[min(len(positivos) - 1, int(len(positivos) * f))] for f in (0.25, 0.5, 0.75)]
    return tuple(q)


def render_status_svg(theme_name: str, stats: ProfileStats, now: datetime) -> str:
    t = THEMES[theme_name]
    w, h = 1200, 340
    c = [moldura(w, h, t, "/status")]
    linhas = (("contributions", f"{stats.total_contributions:,}", "last 12 months"),
              ("repositories", f"{stats.public_repos}", "public"),
              ("stars", f"{stats.total_stars}", ""),
              ("followers", f"{stats.followers}", ""))
    y = 62
    for chave, valor, nota in linhas:
        c.append(texto(40, y, chave, t, "muted", 17))
        c.append(texto(220, y, valor, t, "text", 17, 700))
        if nota:
            c.append(texto(220 + (len(valor) + 2) * 17 * LARGURA_CARACTERE, y, nota, t, "muted", 17))
        y += 29
    y += 14
    celulas = 22
    for nome, pct, _cor in stats.languages[:4]:
        cheias = max(1 if pct > 0 else 0, round(pct / 100 * celulas))
        c.append(texto(40, y, nome.lower(), t, "muted", 17))
        for i in range(celulas):
            cor = t["accent"] if i < cheias else t["faint"]
            c.append(f'<rect x="{220 + i * 11}" y="{y - 13}" width="8" height="14" rx="1" fill="{cor}"/>')
        c.append(texto(220 + celulas * 11 + 12, y, f"{pct:4.1f}%", t, "text", 17))
        y += 28
    # mapa de atividade: uma coluna por semana, um quadrado por dia
    x0, y0, passo, lado = 612, 76, 10.4, 8
    c.append(texto(x0, 62, "activity, last 12 months", t, "muted", 16))
    semanas = stats.weeks[-53:]
    limites = limites_de_nivel([n for s in semanas for _d, n in s])
    mes_anterior = None
    for col, semana in enumerate(semanas):
        for d_iso, n in semana:
            dia = date.fromisoformat(d_iso)
            linha = (dia.weekday() + 1) % 7   # domingo no topo, como no GitHub
            cor = t["cells"][nivel(n, limites)]
            c.append(f'<rect x="{x0 + col * passo:.1f}" y="{y0 + 8 + linha * passo:.1f}" width="{lado}" height="{lado}" '
                     f'rx="1.5" fill="{cor}"><title>{esc(d_iso)}: {n}</title></rect>')
        primeiro = date.fromisoformat(semana[0][0])
        if primeiro.month != mes_anterior and col < len(semanas) - 2:
            if mes_anterior is not None or primeiro.day <= 7:
                c.append(texto(x0 + col * passo, y0 + 8 + 7 * passo + 20, MESES[primeiro.month - 1], t, "muted", 14))
            mes_anterior = primeiro.month
    lx = x0 + 53 * passo - 5 * 12 - 44
    ly = h - 32
    c.append(texto(lx - 8, ly + 9, "less", t, "muted", 14, anchor="end"))
    for i, cor in enumerate(t["cells"]):
        c.append(f'<rect x="{lx + i * 12}" y="{ly}" width="9" height="9" rx="1.5" fill="{cor}"/>')
    c.append(texto(lx + 5 * 12 + 4, ly + 9, "more", t, "muted", 14))
    c.append(texto(40, h - 22, f"updated {now:%Y-%m-%d} from the GitHub GraphQL API", t, "muted", 14))
    return svg(w, h, "".join(c), f"{stats.login}: GitHub status",
               f"{stats.total_contributions} contributions in the last 12 months, {stats.public_repos} public repositories, "
               "top languages and a daily activity map.")


def render_project_card_svg(theme_name: str, projeto: Projeto) -> str:
    t = THEMES[theme_name]
    w, h = 580, 214
    c = [moldura(w, h, t)]
    c.append(texto(26, 44, "~/", t, "muted", 20))
    c.append(texto(26 + 2 * 20 * LARGURA_CARACTERE, 44, projeto.nome, t, "text", 20, 700))
    c.append(texto(w - 26, 44, projeto.linguagem, t, "muted", 16, anchor="end"))
    largura_chars = int((w - 52) / (16 * LARGURA_CARACTERE))
    for i, linha in enumerate(textwrap.wrap(projeto.descricao, largura_chars)[:3]):
        c.append(texto(26, 84 + i * 25, linha, t, "text", 16))
    c.append(f'<line x1="26" y1="160" x2="{w - 26}" y2="160" stroke="{t["faint"]}" stroke-width="1"/>')
    c.append(texto(26, 192, "$", t, "accent", 16, 700))
    c.append(texto(46, 192, projeto.fatos, t, "muted", 16))
    return svg(w, h, "".join(c), projeto.nome, projeto.descricao)


def generate_all(output_dir: Path, stats: ProfileStats, now: datetime) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for theme_name in ("dark", "light"):
        files = {
            f"hero-{theme_name}.svg": render_hero_svg(theme_name, stats),
            f"status-{theme_name}.svg": render_status_svg(theme_name, stats, now),
        }
        for p in PROJETOS:
            files[f"card-{p.nome}-{theme_name}.svg"] = render_project_card_svg(theme_name, p)
        for filename, content in files.items():
            dest = output_dir / filename
            dest.write_text(content, encoding="utf-8", newline="\n")
            written.append(dest)
    return written


def default_stats() -> ProfileStats:
    """Valores de quando não há token (prévia local): calendário de exemplo com 53 semanas."""
    from datetime import timedelta
    hoje = date(2026, 12, 8)
    inicio = hoje - timedelta(days=hoje.weekday() + 1 + 52 * 7)
    semanas = []
    for s in range(53):
        dias = []
        for d in range(7):
            dia = inicio + timedelta(days=s * 7 + d)
            if dia > hoje:
                break
            dias.append((dia.isoformat(), ((s * 7 + d) * 37) % 11 if s > 30 else ((s * 7 + d) * 13) % 4))
        if dias:
            semanas.append(tuple(dias))
    return ProfileStats(
        login=GITHUB_USER, since_year=2018, public_repos=6, total_stars=2, followers=16, total_contributions=3437,
        languages=(("Python", 44.8, "#3572A5"), ("C", 42.3, "#555555"), ("Shell", 11.3, "#89E051"),
                   ("C#", 0.8, "#178600")),
        monthly_counts=(("Nov", 1587), ("Dec", 300)), weeks=tuple(semanas))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gera os SVGs do perfil GitHub mop4r.")
    parser.add_argument("--user", default=GITHUB_USER, help="Usuário GitHub (padrão: mop4r)")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "assets"),
                        help="Pasta de saída para os SVGs")
    parser.add_argument("--offline", action="store_true", help="Não consulta a API do GitHub; usa valores padrão")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if args.offline or not token:
        stats = default_stats()
    else:
        try:
            stats = fetch_github_stats(args.user, token)
        except (http.client.HTTPException, ValueError, OSError) as exc:
            print(f"Erro ao consultar GraphQL do GitHub: {exc}")
            return 1

    written = generate_all(Path(args.out), stats, datetime.now(timezone.utc))
    print(f"Gerados {len(written)} SVGs em {args.out} (contribs={stats.total_contributions}, repos={stats.public_repos})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
