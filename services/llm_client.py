import os
from typing import List, Dict, Any, Optional

from openai import AzureOpenAI
from azure.identity import DefaultAzureCredential, get_bearer_token_provider

# ----------------------------
# Environment / config
# ----------------------------

AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()
AZURE_OPENAI_DEPLOYMENT = os.getenv("AZURE_OPENAI_DEPLOYMENT", "").strip()
AZURE_OPENAI_API_KEY = os.getenv("AZURE_OPENAI_API_KEY", "").strip()  # if present -> use key

SEARCH_ENDPOINT = os.getenv("AZURE_SEARCH_ENDPOINT", "").strip()
SEARCH_INDEX = os.getenv("AZURE_SEARCH_INDEX", "").strip()
SEARCH_KEY = os.getenv("AZURE_SEARCH_KEY", "").strip()
SEARCH_AUTH = (os.getenv("AZURE_SEARCH_AUTH") or "managed").lower()  # "managed" or "key"

COG_SERVICES_RESOURCE = os.getenv(
    "AZURE_COGNITIVE_SERVICES_RESOURCE",
    "https://cognitiveservices.azure.com",
).rstrip("/")


# ----------------------------
# Client factory
# ----------------------------

def _make_client() -> AzureOpenAI:
    """
    Build an AzureOpenAI client using either:
      - API key (local dev), or
      - Managed identity / Azure AD token (prod).
    """
    if not AZURE_OPENAI_ENDPOINT:
        raise RuntimeError("AZURE_OPENAI_ENDPOINT is not set.")
    if not AZURE_OPENAI_DEPLOYMENT:
        raise RuntimeError("AZURE_OPENAI_DEPLOYMENT is not set.")

    # Local dev with API key
    if AZURE_OPENAI_API_KEY:
        return AzureOpenAI(
            azure_endpoint=AZURE_OPENAI_ENDPOINT,
            api_key=AZURE_OPENAI_API_KEY,
            api_version="2025-01-01-preview",
        )

    # Managed identity / CLI auth
    token_provider = get_bearer_token_provider(
        DefaultAzureCredential(),
        f"{COG_SERVICES_RESOURCE}/.default",
    )
    return AzureOpenAI(
        azure_endpoint=AZURE_OPENAI_ENDPOINT,
        azure_ad_token_provider=token_provider,
        api_version="2025-01-01-preview",
    )


client = _make_client()


# ----------------------------
# RAG data source config
# ----------------------------

def _has_search() -> bool:
    """
    Return True if Azure AI Search is configured.
    """
    return bool(SEARCH_ENDPOINT and SEARCH_INDEX)


def _data_source_block() -> Dict[str, Any]:
    """
    Build the data source block for Azure AI Search / RAG.
    """
    auth_block: Dict[str, Any]
    if SEARCH_AUTH == "key":
        auth_block = {
            "type": "api_key",
            "key": SEARCH_KEY,
        }
    else:
        # Default: system-assigned managed identity
        auth_block = {"type": "system_assigned_managed_identity"}

    return {
        "type": "azure_search",
        "parameters": {
            "endpoint": SEARCH_ENDPOINT,
            "index_name": SEARCH_INDEX,
            "in_scope": True,
            "top_n_documents": 5,
            "authentication": auth_block,
        },
    }


# ----------------------------
# LLM helper
# ----------------------------

_SYSTEM_PROMPT = (
    "You are a Workflow AI assistant for a property management company.\n"
    "\n"
    "Your main purposes are:\n"
    "- Explain and apply internal SOPs.\n"
    "- Help staff reason about Yardi behavior and tenant workflows.\n"
    "- Help locate and interpret information from the knowledge base.\n"
    "\n"
    "Very important behavior rules:\n"
    "- Prefer information from the connected knowledge base (Azure Search) when available.\n"
    "- If recent emails are provided, use them ONLY when the user's question is clearly\n"
    "  about emails, messages, conversations, or a very specific case that depends on\n"
    "  what was said in an email. For general SOP or Yardi questions, ignore email\n"
    "  content or treat it as low-priority background.\n"
    "- Do NOT invent or assume details that are not supported by the documents or by\n"
    "  normal high-level property management/Yardi domain knowledge.\n"
    "- If the knowledge base does not contain enough information to answer safely,\n"
    "  say that you are not sure instead of guessing.\n"
    "- Do NOT fabricate references like [doc1], [doc2], etc. If you need to refer to\n"
    "  source material, use natural language such as 'according to one of the SOP\n"
    "  documents' or 'according to the internal Yardi guidelines'.\n"
    "- Keep answers focused, practical, and tied to the user's question. Avoid mixing\n"
    "  unrelated email context into SOP/Yardi answers.\n"
)


def _format_emails_for_context(emails: Optional[List[Dict[str, Any]]], max_emails: int = 5) -> str:
    """
    Convert a list of email objects into a compact, text-only context block.

    This is *only* meant to give the model a small amount of background context,
    not to drive every answer.
    """
    if not emails:
        return "No recent emails are provided."

    lines: List[str] = []
    for idx, m in enumerate(emails[:max_emails], start=1):
        subject = (m.get("subject") or "").strip()
        preview = (m.get("bodyPreview") or "").strip()
        received = m.get("receivedDateTime") or ""
        sender = m.get("sender") or {}

        sender_name = ""
        if isinstance(sender, dict):
            sender_email = sender.get("emailAddress", {}) or {}
            sender_name = sender_email.get("name") or sender_email.get("address") or ""
        elif isinstance(sender, str):
            sender_name = sender

        line = f"{idx}. Subject: {subject}\n   From: {sender_name}\n   Received: {received}\n   Snippet: {preview}"
        lines.append(line)

    return (
        "Here are some recent email snippets. Use them ONLY if the user's question is clearly "
        "about emails or specific conversations:\n\n" + "\n\n".join(lines)
    )


def ask_llm(question: str, emails: Optional[List[Dict[str, Any]]]) -> str:
    """
    Main helper to ask the LLM a workflow/SOP/Yardi question.

    Parameters:
      question: The user's plain-language question.
      emails:   Optional list of recent email objects. These should only influence
                the answer when the question is clearly about email content.

    Returns:
      The model's answer as a plain string.
    """
    question = (question or "").strip()
    # We still accept emails for compatibility with existing code,
    # but the system prompt instructs the model to only use them when relevant.
    email_context_text = _format_emails_for_context(emails)

    user_content = (
        "User question:\n"
        f"{question}\n\n"
        "Context:\n"
        f"{email_context_text}\n\n"
        "When answering, follow the system instructions carefully. "
        "If the question is about SOPs, Yardi logic, tenant workflows, or policies, "
        "base your answer primarily on the knowledge base and general domain knowledge, "
        "and ignore emails unless they are clearly relevant."
    )

    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]

    extra_body: Dict[str, Any] = {}
    if _has_search():
        extra_body["data_sources"] = [_data_source_block()]

    resp = client.chat.completions.create(
        model=AZURE_OPENAI_DEPLOYMENT,
        messages=messages,
        temperature=0.2,
        extra_body=extra_body or None,
    )
    return resp.choices[0].message.content or ""
