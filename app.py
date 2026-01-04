from flask import Flask
from flask_cors import CORS
from routes import bp as api_bp
from dotenv import load_dotenv
import os

# Load environment variables once at startup
load_dotenv()

def _mask(v: str, show: int = 6) -> str:
    """Mask sensitive values for display on the debug page."""
    if not v:
        return ""
    return (v[:show] + "…" + v[-4:]) if len(v) > show + 4 else "****"

def create_app():
    app = Flask(__name__)
    # allow the browser UI to call our JSON routes
    CORS(app, resources={r"/*": {"origins": "*"}})

    # register all routes/HTML in routes.py
    app.register_blueprint(api_bp)

    # simple debug page so you can verify .env is loading
    @app.get("/env")
    def env_echo():
        return f"""
        <h2>Workflow AI Flask Environment</h2>
        <p>Tenant ID: {_mask(os.getenv("TENANT_ID"))}</p>
        <p>Client ID: {_mask(os.getenv("CLIENT_ID"))}</p>
        <p>Shared Mailbox: {os.getenv("SHARED_MAILBOX") or ""}</p>
        <p>Azure OpenAI Endpoint: {os.getenv("AZURE_OPENAI_ENDPOINT") or ""}</p>
        <p>Azure Search Endpoint: {os.getenv("AZURE_SEARCH_ENDPOINT") or ""}</p>
        """

    return app

app = create_app()

if __name__ == "__main__":
    app = create_app()
    # keep port 8000 so your existing front-end link still works
    app.run(host="0.0.0.0", port=8000, debug=True)
