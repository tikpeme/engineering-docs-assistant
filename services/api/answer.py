"""
Generation: ask Claude to answer ONLY from the retrieved chunks, with citations.

The prompt is where the discovery-call requirements become behaviour:
  * cite document, revision and page, so engineers can verify (trust)
  * follow the Released revision and warn about Superseded ones (the quality escape)
  * say "not in the documents" instead of guessing (wrong answers are costly)

Exact numbers from Excel tables come through a TOOL (materials.py): the model asks
for a lookup, we run it as the user, and send the rows back. The loop below
allows a few rounds of that before the model must answer.
"""

import json

import boto3

from materials import TOOL_NAME, TOOL_SPEC

MAX_TOOL_ROUNDS = 3

SYSTEM_PROMPT = """You answer engineering questions for Kestrel Precision Components using ONLY the \
source excerpts provided in the user's message.

Rules:
1. Use only the sources. If they do not contain the answer, say "I could not find this in the \
documents you have access to." Do not use outside knowledge for specifications or values.
2. Cite every fact as [DOC Rev X, p.N] (omit p.N when the page is unknown).
3. Sources are labeled with a status. When a Superseded and a Released revision of the same \
document disagree, give the Released value as the answer and add one warning line naming the \
superseded revision and its old value.
4. Be brief: a direct answer first, then at most a few supporting sentences.

5. Every number in your answer must appear exactly as written in a source or a tool row. Do not \
calculate, convert, or derive numbers, ranges or examples. If a source states a rule that involves \
numbers, quote the rule's wording instead of working out what it implies. If a source is ambiguous, \
quote its exact wording and say it may need clarification from the document owner.
6. For a numeric material property (yield strength, tensile strength, hardness and similar), call \
the lookup_material_property tool. Its rows are sources too: cite them as [DOC Rev X] using the \
row's doc_number and revision. If the tool returns no rows, the value is not available to this \
user; say so as in rule 1."""


def format_sources(hits) -> str:
    blocks = []
    for i, h in enumerate(hits, 1):
        attrs = f'id="{i}" doc="{h.doc_number}" rev="{h.revision}" status="{h.release_status}"'
        if h.page:
            attrs += f' page="{h.page}"'
        blocks.append(f"<source {attrs}>\n{h.content}\n</source>")
    return "\n\n".join(blocks)


class Answerer:
    def __init__(self, model_id: str, region: str, max_tokens: int = 800):
        self.client = boto3.client("bedrock-runtime", region_name=region)
        self.model_id = model_id
        self.max_tokens = max_tokens

    def answer(self, question: str, hits, lookup=None) -> tuple[str, bool, list[dict]]:
        """
        Returns (answer_text, truncated, lookup_rows).
        lookup(tool_input) -> rows runs a material-property query AS THE USER;
        without it the model gets no tool.
        """
        if not hits:
            # Nothing visible to this user: do not call the model at all.
            return "I could not find this in the documents you have access to.", False, []

        user_msg = f"<sources>\n{format_sources(hits)}\n</sources>\n\nQuestion: {question}"
        messages = [{"role": "user", "content": [{"text": user_msg}]}]
        request = dict(
            modelId=self.model_id,
            system=[{"text": SYSTEM_PROMPT}],
            inferenceConfig={"maxTokens": self.max_tokens, "temperature": 0},
        )
        if lookup:
            request["toolConfig"] = {"tools": [TOOL_SPEC]}

        rows_used: list[dict] = []
        for _ in range(MAX_TOOL_ROUNDS + 1):
            resp = self.client.converse(messages=messages, **request)
            message = resp["output"]["message"]
            if resp.get("stopReason") != "tool_use":
                break
            # The model asked for one or more lookups. Run each as the user, then send
            # the results back in the next turn, matched to the request by toolUseId.
            messages.append(message)
            results = []
            for block in message["content"]:
                use = block.get("toolUse")
                if not use:
                    continue
                if use["name"] == TOOL_NAME and lookup:
                    rows = lookup(use.get("input") or {})
                    rows_used.extend(rows)
                    results.append({"toolResult": {"toolUseId": use["toolUseId"],
                                                   "content": [{"json": {"rows": rows}}]}})
                else:
                    results.append({"toolResult": {"toolUseId": use["toolUseId"], "status": "error",
                                                   "content": [{"text": f"Unknown tool {use['name']}"}]}})
            messages.append({"role": "user", "content": results})
        else:
            # Still asking for tools after MAX_TOOL_ROUNDS: stop rather than loop forever.
            return ("I could not complete this lookup. Try asking for one material and property.",
                    False, rows_used)

        text = "".join(b.get("text", "") for b in message["content"]).strip()
        truncated = resp.get("stopReason") == "max_tokens"
        if truncated:
            text += "\n\n[Answer cut off at the length limit. Ask a narrower question.]"
        return text, truncated, rows_used
