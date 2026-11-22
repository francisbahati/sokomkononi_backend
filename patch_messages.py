"""
Badilisha ujumbe wa makosa uliopitwa ("lazima iwe imethibitishwa") kuwa "Akaunti yako haipo active."

Endesha kutoka mzizi wa repo (sokomkononi_backend):
    python patch_messages.py            # dry-run
    python patch_messages.py --apply    # tekeleza
"""
import pathlib
import re
import sys

APPLY = "--apply" in sys.argv
NEW = '"Akaunti yako haipo active."'

# Ujumbe wa mstari mmoja
ONE_LINE = r'"Akaunti yako lazima iwe active na imethibitishwa\."'
# Ujumbe uliogawanywa mistari miwili (string mbili zinazofuatana)
TWO_LINES = r'"Akaunti yako lazima iwe(?: active na)? imethibitishwa "\s*"[^"\n]*"'

EDITS = [
    ("apps/core/permissions.py", ONE_LINE),
    ("apps/transactions/serializers.py", ONE_LINE),
    ("apps/transactions/services/reservation.py", ONE_LINE),
    ("apps/transactions/services/transaction.py", ONE_LINE),
    ("apps/transactions/views.py", TWO_LINES),
    ("apps/deals/permissions.py", TWO_LINES),
]

problems = 0
for path, pattern in EDITS:
    p = pathlib.Path(path)
    if not p.exists():
        print(f"[HAIPO ] {path}")
        problems += 1
        continue
    raw = p.read_bytes().decode("utf-8")
    new, n = re.subn(pattern, NEW, raw)
    if n == 0:
        print(f"[RUKA  ] {path}  (hakuna cha kubadilisha)")
        continue
    if n != 1:
        print(f"[SHAKA ] {path}  (matches={n}, ilitarajiwa 1) — kagua kwa mkono")
        problems += 1
        continue
    print(f"[{'IMEFANYIKA' if APPLY else 'ITABADILIKA'}] {path}")
    if APPLY:
        p.write_bytes(new.encode("utf-8"))

print()
if problems:
    print(f"Kuna {problems} tatizo/matatizo — faili zenye shaka hazijaguswa.")
elif not APPLY:
    print("Dry-run imekamilika. Ongeza --apply kutekeleza.")
else:
    print("Imekamilika. Kagua kwa: git diff --stat")
