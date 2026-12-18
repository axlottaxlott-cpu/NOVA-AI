# NOVA AI Platform Bundle

Complete archive combining:
- `NOVA AI.py` — single-file all-in-one platform (FastAPI core, 18 plugins, OAuth2, billing/quotas, Streamlit UI, LoRA fine-tuning, and config extractor)
- Individual source modules (`ai_platform_core.py`, `ai_plugins.py`, `creative_plugins.py`, `oauth_connectors.py`, `billing_quotas.py`, `platform_ui.py`, `finetune_lora.py`)
- Deployment & configuration files (`requirements.txt`, `Dockerfile`, `docker-compose.yml`, `.env.example`)

## Quick start (single-file)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn nova_ai:app --reload
```

In a second terminal:

```bash
streamlit run "NOVA AI.py" -- ui
```
