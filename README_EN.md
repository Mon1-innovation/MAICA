<h1 align="center">MAICA-Illuminator</h1>
<div align="center">
<img src="https://maica.monika.love/assets/maica-mtts-finish-p.png" width=150>
</div>

<p align="center"><a href="/README.md">中文</a> | English</p>

***

This is the index page of MAICA, you are now at MAICA backend repo.

Full instructions of MAICA can be found at https://maica.monika.love/.

Quickstarting and terms are at https://maica.monika.love/tos.

***

MAICA Submod frontend repository is https://github.com/Mon1-innovation/MAICA_ChatSubmod.

MAICA-MTTS Submod frontend repository is https://github.com/Mon1-innovation/MAICA_MttsSubmod.

***

MAICA backend repository is https://github.com/Mon1-innovation/MAICA.

MAICA backend compact branch repository is https://github.com/Mon1-innovation/MAICA_Server_Submod.

MAICA-MTTS repository is https://github.com/Mon1-innovation/MAICA_MTTS.

***

LOA branch of MAICA core model:
- MAICAv0-LOA6-7B-Instruct: https://huggingface.co/edgeinfinity/MAICAv0-LOA-7B

LIA branch of MAICA core model:
- MAICAv0-LIA6-72B-Instruct: https://huggingface.co/edgeinfinity/MAICAv0-LIA-72B

DAA branch of MAICA core model:
- Original weights
    - MAICAv0-DAA1-72B-Instruct: Not public
    - MAICAv0-DAA2-72B-Instruct: Not public
    - MAICAv1-DAA3-235B-A22B-Instruct: Not public
    - MAICAv1-DAA4-397B-A17B-Instruct: Not public
    - MAICAv1-DAA4L-14B-Instruct: https://huggingface.co/edgeinfinity/MAICAv1-DAA4L-14B-Instruct
    - MAICAv1-DAA4E1-397B-A17B-Instruct: Not public
    - MAICAv1-DAA4E1-27B-Dense-Instruct: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-27B-Dense-Instruct
    - MAICAv1-DAA4E1-35B-A3B-Instruct: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-35B-A3B-Instruct
    - MAICAv1-DAA4E1-180B-A6B-Instruct: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-180B-A6B-Instruct
- Quantizations
    - MAICAv1-DAA4L-14B-Instruct-GGUF: https://huggingface.co/edgeinfinity/MAICAv1-DAA4L-14B-Instruct-GGUF
    - MAICAv1-DAA4E1-27B-Dense-Instruct-GGUF: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-27B-Dense-Instruct-GGUF
    - MAICAv1-DAA4E1-35B-A3B-Instruct-GGUF: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-35B-A3B-Instruct-GGUF
    - MAICAv1-DAA4E1-180B-A6B-Instruct-GGUF: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-180B-A6B-Instruct-GGUF
    - MAICAv1-DAA4E1-180B-A6B-Instruct-MXFP8-W8A16: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-180B-A6B-Instruct-MXFP8-W8A16
    - MAICAv1-DAA4E1-180B-A6B-Instruct-NVFP4-W4A16: https://huggingface.co/edgeinfinity/MAICAv1-DAA4E1-180B-A6B-Instruct-NVFP4-W4A16

MAICA-MTTS model:
- MTTSv0-VoiceClone: https://huggingface.co/edgeinfinity/MTTSv0-VoiceClone
- MTTSv1-VoiceClone: https://huggingface.co/edgeinfinity/MTTSv1-VoiceClone
- MTTSv2-VoiceClone: https://huggingface.co/edgeinfinity/MTTSv2-VoiceClone

Basic datasets of MAICA: 
- https://huggingface.co/datasets/edgeinfinity/MAICA_ds_basis

***

MAICA related documents are at https://github.com/Mon1-innovation/MAICA/tree/main/document.

***

> Anything below this point is written by AI.

## Quick start

MAICA requires Python 3.12 or newer and supports Windows and Linux. The core and MFocus models are separately deployed OpenAI-compatible Responses API endpoints. MySQL/MariaDB is recommended for public services; SQLite is supported for local testing.

```bash
python -m pip install -e .
maica -t create
# Edit .env and configure MAICA_IS_REAL_ENV, databases, MCORE, and MFOCUS.
maica -e .env
```

WebSocket and HTTP listen on ports 5000 and 6000 by default. See `maica/env_basis`, `document/Backend Deployment.md`, and `document/API Documents.md` for configuration and protocol details.

## Development

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
python -m ruff check maica tests examples
```

Scripts in `examples/` are manual integration checks requiring real external services. Public deployments should terminate TLS at a reverse proxy, prefer the HTTP `Authorization: Bearer` header, protect `maica/keys/prv.key`, verify NVWatcher SSH host keys, and configure the hostname/IP/CIDR rules in `MAICA_MVISTA_TRUSTED`.
