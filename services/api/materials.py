"""
Structured lookups: exact material properties from the material_properties table.

Why a tool and not more chunks: Excel values were loaded as SQL rows because a
number like "145 ksi" loses its row and column context once it is chunked and
embedded. Vector search finds passages that MEAN something similar; it cannot
answer "the value in this row for this condition". So the model gets a tool,
decides when a question needs exact table data, and we run the query.

Security rules (the reason this file is short and boring):
  * The model never writes SQL. It fills in three plain text fields; this file
    owns the one parameterized query.
  * The query runs AS THE USER: the same read-only transaction, SET LOCAL ROLE
    app_reader and user groups as retrieval.py, so RLS on material_properties
    decides which rows exist. A user who cannot see the spreadsheet gets an
    empty result, never a refusal the model could argue with.
"""

TOOL_NAME = "lookup_material_property"

TOOL_SPEC = {
    "toolSpec": {
        "name": TOOL_NAME,
        "description": (
            "Look up exact material property values (for example yield strength, tensile "
            "strength, hardness) from Kestrel's material properties table. Use it whenever "
            "a question asks for a numeric material property. Returns matching rows with "
            "their units and the source document to cite. Leave a field empty to match any value."
        ),
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "material": {"type": "string", "description": "Alloy name, e.g. '17-4 PH' or 'Ti-6Al-4V'"},
                "property": {"type": "string", "description": "e.g. 'yield strength', 'hardness'; empty for all"},
                "condition": {"type": "string", "description": "Heat treat condition, e.g. 'H1025'; empty for all"},
            },
            "required": ["material"],
        }},
    }
}

# Matching ignores case, spaces and punctuation ("17-4PH" = "17-4 PH", "yield strength"
# = "yield_strength"), in either direction ("17-4 PH stainless" finds "17-4 PH").
# An empty input matches everything, because strpos(x, '') is 1.
_NORM = "regexp_replace(lower({}), '[^a-z0-9]', '', 'g')"


def _match(column: str, param: str) -> str:
    col, val = _NORM.format(column), _NORM.format(param)
    return f"(strpos({col}, {val}) > 0 OR strpos({val}, {col}) > 0)"


LOOKUP_SQL = f"""
SELECT m.material, coalesce(m.condition, ''), m.property, m.value, m.unit,
       d.doc_number, d.revision
FROM material_properties m
JOIN documents d ON d.id = m.source_doc_id
WHERE {_match("m.material", ":material")}
  AND ({_NORM.format(":property")} = '' OR {_match("m.property", ":property")})
  AND ({_NORM.format(":condition")} = '' OR {_match("coalesce(m.condition, '')", ":condition")})
ORDER BY m.material, m.condition, m.property
LIMIT 25
"""


def _number(v):
    try:
        f = float(v)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return str(v)


class MaterialLookup:
    def __init__(self, db):
        self.db = db

    def run(self, tool_input: dict, groups: list[str]) -> list[dict]:
        params = {k: str(tool_input.get(k) or "").strip()[:100] for k in ("material", "property", "condition")}
        if not params["material"]:
            return []
        with self.db.transaction(readonly=True) as tx:
            tx.execute("SET LOCAL ROLE app_reader")
            tx.execute("SELECT set_config('app.user_groups', :g, true)", {"g": ",".join(groups)})
            rows = tx.execute(LOOKUP_SQL, params).rows
        return [
            {"material": r[0], "condition": r[1], "property": r[2], "value": _number(r[3]),
             "unit": r[4], "doc_number": r[5], "revision": r[6]}
            for r in rows
        ]
