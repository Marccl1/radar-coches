"""Rutas de cada radar. Sin perfil: el radar de chollos de siempre (config.toml, data/, docs/).
Con --perfil reventa: config-reventa.toml, data/reventa/ y docs/reventa/."""
from pathlib import Path

RAIZ = Path(__file__).parent


def rutas(perfil=None):
    if not perfil:
        return RAIZ / "config.toml", RAIZ / "data", RAIZ / "docs"
    if not perfil.isalnum():
        raise SystemExit(f"Perfil no válido: {perfil!r}")
    return RAIZ / f"config-{perfil}.toml", RAIZ / "data" / perfil, RAIZ / "docs" / perfil
