"""Oculta los datos personales de las decisiones cerradas antes de que existiera esa protección.

    python scripts/redact_history.py           # solo cuenta, no cambia nada
    python scripts/redact_history.py --apply   # reescribe el registro; no se puede deshacer

Usa la base de JEV_GUARD_DATABASE_URL, DATABASE_URL o JEV_GUARD_DB y el perfil de JEV_GUARD_PROFILE.
Define antes JEV_GUARD_PII_KEY, la misma del servidor, para que los seudónimos coincidan.
Las retenidas sin resolver no se tocan: se ocultan cuando alguien decide.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from guard.events import EventBus  # noqa: E402
from guard.service import GuardService  # noqa: E402
from guard.store import DecisionStore  # noqa: E402

PAGE = 500


def redact_history(service: GuardService, apply: bool) -> int:
    changed, offset = 0, 0
    while rows := service.store.list(status="final", limit=PAGE, offset=offset):
        for row in rows:
            if row["decision"].get("redacted"):
                continue
            changed += 1
            if apply:
                service.store.rewrite(row["decision_id"], *service.redact(row["decision"], row["action"]))
        offset += PAGE
    return changed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="Reescribe el registro")
    args = ap.parse_args()
    db = (os.environ.get("JEV_GUARD_DATABASE_URL") or os.environ.get("DATABASE_URL")
          or os.environ.get("JEV_GUARD_DB", str(ROOT / "data" / "runtime" / "guard.db")))
    if "://" not in db and not Path(db).exists():
        sys.exit(f"No existe la base {db}.")
    if args.apply and not os.environ.get("JEV_GUARD_PII_KEY"):
        sys.exit("Define JEV_GUARD_PII_KEY, la misma del servidor, antes de usar --apply.")
    service = GuardService(store=DecisionStore(db), second_opinion=False, events=EventBus())
    if service.redactor is None:
        sys.exit("El perfil tiene privacy.redact en false.")
    n = redact_history(service, args.apply)
    print(f"{n} decisiones reescritas." if args.apply else f"{n} decisiones con datos sin ocultar. Usa --apply para reescribirlas.")
    service.close()


if __name__ == "__main__":
    main()
