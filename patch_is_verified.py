"""
Ondoa is_verified kwenye mikagua ya VITENDO (is_verified inabaki kama beji ya trust tu).

Endesha kutoka mzizi wa repo (sokomkononi_backend):
    python patch_is_verified.py            # inaonyesha kitakachobadilika (dry-run)
    python patch_is_verified.py --apply    # inatekeleza mabadiliko

Ni salama kuiendesha tena: ikikuta tayari imerekebishwa, inaruka.
"""
import pathlib
import re
import sys

APPLY = "--apply" in sys.argv
ROOT = pathlib.Path(".")

# (faili, regex, mbadala, idadi inayotarajiwa)
EDITS = [
    ("apps/transactions/views.py",
     r"user\.is_active and user\.is_verified", "user.is_active", 1),
    ("apps/transactions/serializers.py",
     r"not user\.is_active or not user\.is_verified", "not user.is_active", 1),
    ("apps/transactions/services/reservation.py",
     r"not user\.is_active or not user\.is_verified", "not user.is_active", 1),
    ("apps/transactions/services/transaction.py",
     r"not user\.is_active or not user\.is_verified", "not user.is_active", 1),
    ("apps/core/permissions.py",
     r"u\.is_active and u\.is_verified", "u.is_active", 1),
    ("apps/deals/permissions.py",
     r"\r?\n[ \t]+and user\.is_verified(?=\r?\n)", "", 1),
    ("apps/boosting/services/boost.py",
     r"[ \t]+if not user\.is_verified:\r?\n[ \t]+raise ValidationError\([^\n]*\)\r?\n", "", 1),
    ("apps/leading_fees/services/leading.py",
     r"[ \t]+if not user\.is_verified:\r?\n[ \t]+raise ValidationError\([^\n]*\)\r?\n", "", 1),
]

problems = 0
for path, pattern, repl, expected in EDITS:
    p = ROOT / path
    if not p.exists():
        print(f"[HAIPO ] {path}  (endesha kutoka mzizi wa repo)")
        problems += 1
        continue
    raw = p.read_bytes().decode("utf-8")
    new, n = re.subn(pattern, repl, raw)
    if n == 0:
        print(f"[RUKA  ] {path}  (hakuna cha kubadilisha, labda tayari imefanyika)")
        continue
    if n != expected:
        print(f"[SHAKA ] {path}  (matches={n}, ilitarajiwa {expected}) — kagua kwa mkono")
        problems += 1
        continue
    print(f"[{'IMEFANYIKA' if APPLY else 'ITABADILIKA'}] {path}")
    if APPLY:
        p.write_bytes(new.encode("utf-8"))

print()
if problems:
    print(f"Kuna {problems} tatizo/matatizo — hakuna faili lenye shaka lililobadilishwa.")
elif not APPLY:
    print("Dry-run imekamilika. Ongeza --apply kutekeleza.")
else:
    print("Imekamilika. Kagua kwa: git diff")
