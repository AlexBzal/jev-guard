"""La interfaz no tiene compilación: esta prueba carga cada módulo con Node para detectar
errores de sintaxis o importaciones rotas, que en el navegador dejan la página en blanco
sin ningún mensaje visible."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parent.parent / "ui" / "js"
MODULES = sorted(p for p in UI.rglob("*.js") if p.name != "app.js")  # app.js arranca con el DOM


@pytest.mark.skipif(shutil.which("node") is None, reason="Node no está instalado")
def test_ui_modules_load():
    script = (
        "const files = JSON.parse(process.argv[1]);"
        "Promise.all(files.map(f => import(f).then(() => null, e => f + ': ' + e.message)))"
        ".then(r => { const bad = r.filter(Boolean); console.log(JSON.stringify(bad)); process.exit(bad.length ? 1 : 0); });"
    )
    urls = [p.as_uri() for p in MODULES]
    result = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(urls)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node no está instalado")
def test_app_entry_has_valid_syntax():
    # app.js toca el DOM al cargarse, así que solo se valida su sintaxis.
    code = (UI / "app.js").read_text(encoding="utf-8")
    result = subprocess.run(["node", "--input-type=module", "--check"], input=code, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stderr


LOAD_STORE = """
const [session, state, denied] = JSON.parse(process.argv[1]);
const data = {
  "/health": { jev: "simulated" },
  "/v1/profile": { profile: "demo", company: { name: "Nimbus" }, agents: {} },
  "/v1/scenarios": [{ id: "caso-1" }],
  "/v1/policy": { policy: {}, questions: {} },
};
globalThis.window = new EventTarget();
globalThis.fetch = async (path) => path === "/v1/policy" && denied
  ? { ok: false, status: denied, text: async () => JSON.stringify({ detail: "sin acceso" }) }
  : { ok: true, status: 200, text: async () => JSON.stringify(data[path]) };
await (await import(session)).loadStore();
console.log(JSON.stringify((await import(state)).store));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node no está instalado")
@pytest.mark.parametrize("denied", [0, 401, 403])
def test_store_has_what_the_views_need(denied):
    """Sin casos ni perfil, el Laboratorio queda vacío sin ningún error en la consola."""
    args = json.dumps([(UI / "session.js").as_uri(), (UI / "state.js").as_uri(), denied])
    result = subprocess.run(["node", "--input-type=module", "-e", LOAD_STORE, args],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    store = json.loads(result.stdout)
    assert store["health"] and store["profile"]["company"]["name"] == "Nimbus"
    assert store["scenarios"] == [{"id": "caso-1"}]
    assert (store["policy"] is None) == bool(denied)


def test_app_loads_the_store_and_only_uses_existing_ids():
    code = (UI / "app.js").read_text(encoding="utf-8")
    html = (UI.parent / "index.html").read_text(encoding="utf-8")
    assert "await loadStore()" in code
    ids = set(re.findall(r'getElementById\("([^"]+)"\)', code))
    missing = {i for i in ids if f'id="{i}"' not in html + code}
    assert not missing
    assert {"company-name", "company-profile"} <= ids
