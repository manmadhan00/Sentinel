"""Optional LLM layer (Ollama or any OpenAI-compatible endpoint).
The agent works fully offline without it; when configured, the LLM breaks close
ties between hypotheses and writes the executive summary of the postmortem."""
from __future__ import annotations

import json
import os
import urllib.request


class LLM:
    def __init__(self, base_url: str, model: str, api_key: str = ""):
        self.base, self.model, self.key = base_url.rstrip("/"), model, api_key

    @classmethod
    def from_env(cls):
        url = os.getenv("LLM_BASE_URL")        # e.g. http://localhost:11434/v1 for Ollama
        return cls(url, os.getenv("LLM_MODEL", "llama3.1"), os.getenv("LLM_API_KEY", "")) if url else None

    def _chat(self, prompt: str) -> str | None:
        body = json.dumps({"model": self.model, "temperature": 0, "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request(f"{self.base}/chat/completions", body, {"Content-Type": "application/json",
                                     **({"Authorization": f"Bearer {self.key}"} if self.key else {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)["choices"][0]["message"]["content"]
        except Exception:
            return None

    def choose(self, hyps) -> int | None:
        listing = "\n".join(f"{i}. {h.kind} on {h.service}: {'; '.join(h.evidence)}" for i, h in enumerate(hyps))
        out = self._chat(f"You are an SRE. Which root-cause hypothesis is best supported by the evidence? "
                         f"Answer with the number only.\n{listing}")
        try:
            i = int((out or "").strip()[0])
            return i if 0 <= i < len(hyps) else None
        except (ValueError, IndexError):
            return None

    def summarize(self, postmortem: str) -> str | None:
        return self._chat("Write a 3-sentence executive summary of this incident for engineering leadership. "
                          "Use only facts present in the report.\n\n" + postmortem)
