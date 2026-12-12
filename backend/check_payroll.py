import traceback
from pathlib import Path
from app.services.translator import translate_source

cob = next(Path("..").rglob("payroll.cob"))
src = cob.read_text(encoding="utf-8")
print("File:", cob)
try:
res = translate_source(src)
print("OK:", len(res.python_source), "rules:", len(res.rules), "mappings:", len(res.mappings))
print(res.python_source[:300])
except Exception as exc:
traceback.print_exc()
print("CAUSE:", type(exc.__cause__), exc.__cause__)