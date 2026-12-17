"""OpenAI-compatible client (Ollama, vLLM, or a hosted gateway) with an ordered fallback chain."""
import hashlib
import json
import os
import urllib.request
from pathlib import Path

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"


class ModelUnavailable(Exception): ...


def load_prompt(name):
    """Returns (text, version). The content hash goes in every trace, so an edit that
    forgets to bump the file name is still visible."""
    text = (PROMPTS / f"{name}.md").read_text()
    return text, f"{name}@{hashlib.sha256(text.encode()).hexdigest()[:8]}"


class LLM:
    def __init__(self, base_url, models, embed_model=None, api_key="", timeout_s=20):
        self.base_url, self.models = base_url.rstrip("/"), models
        self.embed_model, self.api_key, self.timeout_s = embed_model, api_key, timeout_s

    @classmethod
    def from_env(cls):
        """None when LLM_BASE_URL is unset: the agent then runs rules + verbatim quotes only."""
        if not os.getenv("LLM_BASE_URL"):
            return None
        return cls(os.environ["LLM_BASE_URL"],
                   os.getenv("LLM_MODELS", "qwen2.5:7b,qwen2.5:3b").split(","),
                   os.getenv("EMBED_MODEL"), os.getenv("LLM_API_KEY", ""),
                   float(os.getenv("LLM_TIMEOUT_S", "20")))

    def _post(self, route, body):
        request = urllib.request.Request(
            self.base_url + route, json.dumps(body).encode(),
            {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"})
        with urllib.request.urlopen(request, timeout=self.timeout_s) as r:
            return json.load(r)

    def embed(self, texts):
        rows = self._post("/embeddings", {"model": self.embed_model, "input": texts})["data"]
        return [r["embedding"] for r in rows]

    def ask(self, prompt_name, payload, schema, trace, accept):
        """Try each model in order. `accept` parses and verifies; if it raises, the output is
        treated exactly like an outage and the next model is tried."""
        prompt, version = load_prompt(prompt_name)
        for model in self.models:
            try:
                with trace.span("llm", model=model, prompt=version) as span:
                    reply = self._post("/chat/completions", {
                        "model": model, "temperature": 0, "max_tokens": 500,
                        "messages": [{"role": "system", "content": prompt},
                                     {"role": "user", "content": json.dumps(payload)}],
                        "response_format": {"type": "json_schema", "json_schema": {
                            "name": "reply", "strict": True, "schema": schema}}})
                    usage = reply.get("usage") or {}
                    span["tokens_in"] = usage.get("prompt_tokens", 0)
                    span["tokens_out"] = usage.get("completion_tokens", 0)
                    trace.data["tokens_in"] += span["tokens_in"]
                    trace.data["tokens_out"] += span["tokens_out"]
                    return accept(json.loads(reply["choices"][0]["message"]["content"]))
            except Exception:
                continue  # already recorded on the span
        raise ModelUnavailable("no configured model gave a usable reply")
