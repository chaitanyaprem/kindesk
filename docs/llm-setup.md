# LLM setup

KinDesk ships **zero model weights**. It talks to OpenAI-compatible
`/v1/chat/completions` endpoints that you run yourself. This guide covers the router, example
server commands, sizing, and verification.

> **Model terms.** MedGemma and Gemma are Google models distributed under Google's HAI-DEF /
> Gemma Terms of Use. You download and run them independently, and you are responsible for
> complying with those terms (including any acceptable-use and redistribution restrictions).
> KinDesk is not affiliated with Google and does not redistribute weights.

---

## 1. How the router works

`backend/llm_router.py` builds an ordered tier list from your `KINDESK_*` settings and tries
each tier in turn until one answers.

| Tier | Env prefix | Capabilities | Typical use |
| --- | --- | --- | --- |
| 1 `primary` | `KINDESK_PRIMARY_LLM_*` | vision + thinking + tools | GPU host running vLLM or llama.cpp |
| 2 `secondary` | `KINDESK_SECONDARY_LLM_*` | vision + thinking + tools | Second local server; optional |
| 2b `chat_fallback` | `KINDESK_CHAT_FALLBACK_LLM_*` | tools + thinking, **no vision**, chat only | Small text model used for Ask KinDesk when vision tiers are down; **empty URL disables it** |
| 3 `fallback` | `KINDESK_FALLBACK_LLM_*` | tools only, text-only | Local Ollama; chat strips image parts |

**Failover triggers:** connect timeout, connection error, read timeout before the first token,
read/write/pool errors, `RemoteProtocolError`, HTTP 5xx, and — on any non-final tier — HTTP 404
(the configured model is not deployed there). For chat, a vision request tries the vision
tiers first and then degrades to text-only tiers with image parts removed. Document
extraction that needs vision only uses vision-capable tiers, so pictures are never sent to a
text-only tier.

Chat-only tiers are excluded from document extraction and parsing, so ingestion always stays
on the vision/extraction tiers.

**Hard payload invariant:** `tools` and `response_format` are never combined in one request —
OpenAI-compatible servers reject that combination, so `build_chat_payload()` raises
`ValueError` instead of sending it. Structured extraction uses
`response_format={"type":"json_object"}` with thinking disabled; agentic chat uses `tools`
with thinking enabled.

If a tier rejects tool calling (HTTP 400), the router detects it and retries that request
without tools rather than failing the turn.

**Timeouts:** `*_CONNECT_TIMEOUT` guards endpoint establishment (this is what triggers
failover). Generation itself uses a long read timeout so slow local models are not cut off
mid-answer.

## 1a. Choose the server in Settings

You can pick the primary AI server inside the app instead of editing environment variables. Open
**Settings → AI server**, enter the **Address** of an OpenAI-compatible server on this computer
or your own network (for example `http://127.0.0.1:11434`), enter its **Model**, and tick **This
model can read pictures** only if the model supports images (needed for photos and scanned pages;
leave it off if you are not sure). **Test connection** lists the models the server reports, and
**Save** stores the setting on this device only. It overrides `KINDESK_PRIMARY_LLM_*` for the
primary tier; **Use the default** clears it and returns to the environment configuration.

Only loopback, RFC 1918 private LAN, IPv6 ULA (`fc00::/7`), and Tailscale (`100.64.0.0/10`)
addresses are accepted, and the address is re-checked before every request. Public, link-local,
unspecified, and multicast addresses are refused, so KinDesk cannot send a report to a server on
the public internet through this setting.

Plain `http://` to another machine is unencrypted: reports and page images are readable to anyone
who can watch your network. The Settings form warns about this; use it only on a network you
trust (or use HTTPS / WireGuard / Tailscale).

For **Ollama on another machine**, Ollama must listen on the network before KinDesk can reach it.
Start it with `OLLAMA_HOST=0.0.0.0 ollama serve` (or bind to that machine's specific LAN address),
then enter `http://<machine-ip>:11434` in Settings. Expose it only on a trusted network.

## 2. Example server commands

### vLLM (Tier 1 / Tier 2)

```bash
vllm serve <model-id> \
  --host 127.0.0.1 --port 8010 \
  --served-model-name <model-id> \
  --max-model-len 8192 \
  --limit-mm-per-prompt image=4
```

`--served-model-name` must match `KINDESK_PRIMARY_LLM_MODEL` (or the secondary equivalent) —
the router sends that exact string as `model`.

### llama.cpp (Tier 1 / Tier 2)

```bash
llama-server \
  --host 127.0.0.1 --port 8103 \
  --model /path/to/model.gguf \
  --alias <model-id> \
  --ctx-size 8192 \
  --jinja
```

For **vision** models, also pass the multimodal projector:

```bash
  --mmproj /path/to/mmproj.gguf
```

Without `--mmproj` a vision model silently ignores images; KinDesk will then receive text-only
behaviour from a tier it believes is vision-capable.

### Ollama (Tier 3, text-only)

```bash
ollama serve                     # listens on 127.0.0.1:11434
ollama pull <model-id>
```

Point `KINDESK_FALLBACK_LLM_URL` at `http://127.0.0.1:11434/v1` and
`KINDESK_FALLBACK_LLM_MODEL` at the Ollama model tag.

### Optional chat-only tier (Tier 2b)

```bash
KINDESK_CHAT_FALLBACK_LLM_URL=http://127.0.0.1:8104/v1
KINDESK_CHAT_FALLBACK_LLM_MODEL=<small-chat-model>
KINDESK_CHAT_FALLBACK_CONNECT_TIMEOUT=5.0
```

Leave the URL empty to disable the tier entirely.

## 3. Rough VRAM sizing

Rules of thumb, not guarantees — real usage depends on quantization, context length, batch
size, and the serving engine:

- **Weights** ≈ `parameters × bits / 8`. A 4-bit 4B model is ~2.5 GB; a 4-bit 26B model is
  ~15 GB. Mixture-of-experts models still need **all** experts resident, even when only a few
  are active per token.
- **KV cache** grows with context length and concurrency; budget several GB for 8k+ contexts
  and leave headroom so requests are not evicted mid-generation.
- **Vision projector** adds a few hundred MB when `--mmproj` / multimodal weights are loaded.

| Model class | Typical VRAM (4-bit, 8k context) |
| --- | --- |
| 3–4B text | 6–8 GB |
| 7–9B text | 10–14 GB |
| 12–14B | 16–24 GB |
| 26B-class MoE | 24–48 GB (all experts resident) |
| 30B+ dense | 40 GB+ — or run on CPU, slowly |

If a tier cannot fit on the GPU, either quantize harder, shorten `--max-model-len`, or run it
on CPU as a lower tier and keep the fast model as Tier 1. A slow tier that eventually answers
is still better than a fast tier that fails over.

## 4. Verifying tier health

With the server running and a session cookie:

```bash
curl -s -b cookies.txt http://127.0.0.1:8770/api/system/status | jq .llm
```

Each tier reports `status` (`online` / `offline`), latency, model counts, `model_available`
(whether the configured model is listed, with `X` and `X:latest` treated as equal), and the
configured connect timeout; the block also carries `active_tier`, `last_failover_at`,
`last_failover_reason`, and per-tier error counts. The Settings modal in the UI shows the same
data. `GET /api/health` (no auth) is the cheap liveness probe.

## 4a. Reports saved without an AI server

If no AI server was reachable when a report was uploaded, the report is saved with status
“Saved, not analysed”. Open Reports and use the waiting banner’s **Analyse** / **Analyse all**
button (or **Analyse now** on the report itself) once a server is running. Nothing starts by
itself: analysing a report can take ten minutes or more, so it only runs when you ask.

Photos and scanned pages need a vision tier (`primary` or `secondary`); they are no longer
sent to a text-only fallback with their images stripped. Text reports can use any usable tier.
If only the text-only fallback is available, the banner analyses text reports and explains
that pictures still need a vision server.

## 5. Transport warning: where does document text go?

Extraction sends **document text and page images** to the configured tier. If that tier is on
another machine, that traffic crosses the network:

- **Prefer loopback** (`127.0.0.1`) — model and app on the same host, nothing leaves the box.
- If a GPU host is separate, carry the traffic over **WireGuard/Tailscale or TLS**. Plain HTTP
  to a non-loopback LAN address means lab values and scan images travel **unencrypted** on
  that link.
- Never point a tier at a third-party cloud endpoint unless you have deliberately accepted
  sending health data to that provider.

## 6. Customizing models and labels

Model IDs and endpoints are entirely `.env`-driven — swap in any OpenAI-compatible server
without touching code.

The **UI tier labels** are currently opinionated and hardcoded for convenience. If you run
different models, update the label maps in:

- `frontend/src/components/Header.tsx`
- `frontend/src/components/NavBar.tsx`
- `frontend/src/components/AskKinDeskView.tsx`
- `frontend/src/components/SettingsModal.tsx`

Each contains a small `primary` / `secondary` / `chat_fallback` / `fallback` → display-string
map. Rebuild the SPA afterwards (`cd frontend && pnpm build`).
