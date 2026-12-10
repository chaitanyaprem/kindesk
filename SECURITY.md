# Security Policy

KinDesk stores family health records, so we take security reports seriously and handle them
privately.

> ## ⚠️ NEVER include real medical data
>
> **Do not attach real medical reports, lab PDFs, prescriptions, scan images, screenshots of
> real patient data, `.env` files, or any other personal health information (PHI) to a GitHub
> issue, pull request, discussion, or security report — public or private.**
>
> Reproduce with **100% synthetic data** (made-up names, invented values, generated images) in
> a throwaway vault. A report that contains real health data cannot be safely triaged and will
> be closed.

---

## Reporting a vulnerability

**Preferred channel — GitHub private vulnerability reporting.** Open the repository's
**Security** tab and click **Report a vulnerability**. This creates a private advisory visible
only to the maintainers, and lets us discuss a fix and a coordinated disclosure timeline with
you.

If private reporting is not enabled on the repository you are using, open a **public issue
that contains no technical details** — just say that you have a security report to share and
ask for a private channel. Do not paste the finding, reproduction steps, or any data into the
public issue.

Please do **not** report security problems through public issues, discussions, or social
media.

## What to include

- **Summary** — what the problem is and where (component, endpoint, file).
- **Impact** — what an attacker could achieve, and what preconditions are needed (e.g. an
  authenticated household session, LAN access, a crafted document).
- **Reproduction** — minimal steps with **synthetic** data: requests, payloads, or a small
  script. A throwaway `KINDESK_DATA_DIR=$(mktemp -d)` vault is ideal.
- **Environment** — KinDesk version/commit, OS, Python and Node versions, and which LLM tiers
  were configured (never include endpoints that reveal private network details).
- **Suggested fix** — optional, but welcome.

## What to expect

- Acknowledgment that the report was received, and an initial assessment.
- A fix or mitigation plan, and a coordinated disclosure date.
- Credit in the release notes if you would like it (tell us how to attribute you).

Please give us a reasonable window to ship a fix before public disclosure.

## Scope

In scope: the FastAPI backend, the React SPA, the ingestion pipeline, the LLM router, auth and
session handling, vault permissions, and the bundled deployment template.

Out of scope: vulnerabilities in the model servers you run yourself (vLLM, llama.cpp, Ollama),
in third-party dependencies (report those upstream — though we are happy to take a heads-up),
and issues that require an attacker to already have the household passphrase **and** local
access to the vault files.

Deployment hardening guidance — encryption at rest, TLS, session rotation — lives in
[`docs/security.md`](docs/security.md).
