from flask import Blueprint, request, jsonify, render_template, redirect
import os
import re
from typing import List, Dict, Any

from services.graph_client import (
    get_recent_emails_for_context,
    find_files_in_onedrive,
    search_shared_mailbox_messages,
)
from services.llm_client import ask_llm

# Optional SOP RAG
try:
    from services.ai_search import ask_ai as ask_sop_ai
    _SOP_OK = True
except Exception:
    ask_sop_ai = None
    _SOP_OK = False

bp = Blueprint("api", __name__)


# ----------------------------
# Helper functions
# ----------------------------

def _is_file_lookup(question: str) -> bool:
    """
    Decide if the user is asking to *find or open a file* versus asking a
    workflow / SOP question.

    We only treat it as a file lookup when:
    - The question clearly talks about files/attachments/paths, OR
    - The question combines 'where/find/get/send/share' with document-y words
      like lease, contract, disclosure, agreement, etc.

    This avoids mis-classifying normal workflow questions like:
      'How do I process a tenant move-in?'
    as file searches, while still catching:
      'Where is the tenant disclosure form for B-1209?'
    """
    q = (question or "").lower()

    # Strong file-related words (always imply file search).
    strong_file_words = [
        "file", "files", "document", "doc", "pdf", "xlsx", "xls",
        "ppt", "pptx", "docx", "attachment", "attachments",
        "link", "download", "path", "location",
    ]

    if any(w in q for w in strong_file_words):
        return True

    # Phrases that strongly imply "locate a file"
    locator_phrases = [
        "where is", "where can i find", "find me", "do we have",
        "show me", "send me", "share the", "share it", "open the",
    ]

    # Words that usually correspond to specific documents
    doc_words = [
        "contract", "lease", "agreement", "disclosure", "form",
        "tenant disclosure",
    ]

    if any(p in q for p in locator_phrases) and any(dw in q for dw in doc_words):
        return True

    return False


def _is_email_question(question: str) -> bool:
    """
    Decide if the user is explicitly asking about emails / messages.

    Only in these cases should we pull recent emails and let them influence
    the answer. For pure SOP/Yardi/workflow questions, this returns False.
    """
    q = (question or "").lower()
    if not q:
        return False

    email_words = [
        "email", "e-mail", "inbox", "message", "messages",
        "what did", "what did the owner say",
        "summarize the email", "summarize my emails",
        "latest emails", "recent emails",
        "reply to", "respond to", "forward this email",
    ]

    return any(w in q for w in email_words)


def _friendly_location(parent_path: str) -> str:
    """
    Convert Graph parentReference.path like:
      '/drives/{id}/root:/SOP'
    into: 'OneDrive /SOP'
    """
    if not parent_path:
        return "OneDrive (root folder)"

    txt = parent_path
    if "root:" in txt:
        txt = txt.split("root:", 1)[1]
    txt = txt.lstrip(":/")
    if not txt:
        return "OneDrive (root folder)"
    return f"OneDrive /{txt}"


def _extract_query_tokens(q: str) -> List[str]:
    """Tokens that matter for ranking (ignore stopwords)."""
    stop = {
        "where", "is", "the", "a", "an", "of", "in", "on", "for",
        "to", "and", "or", "do", "we", "have", "any", "file",
        "files", "document", "documents", "form",
    }
    tokens: List[str] = []
    for tok in re.split(r"[^a-zA-Z0-9\-]+", (q or "").lower()):
        tok = tok.strip()
        if not tok or tok in stop:
            continue
        tokens.append(tok)
    return tokens


def _score_file_for_question(f: Dict[str, Any], tokens: List[str], question: str) -> int:
    """Higher score = more relevant to the question."""
    name = (f.get("name") or "").lower()
    loc = (f.get("location") or "").lower()
    score = 0

    for t in tokens:
        if t in name:
            score += 3
        if t in loc:
            score += 1

    q_lower = question.lower()
    if "tenant disclosure" in q_lower and "tenant disclosure" in name:
        score += 10
    if "b-1209" in q_lower and "b-1209" in name:
        score += 10

    return score


# ----------------------------
# HTML UI
# ----------------------------

@bp.route("/chat", methods=["GET"])
def chat_page():
    return render_template("index.html")


@bp.route("/", methods=["GET"])
def root():
    return redirect("/chat", code=302)


# ----------------------------
# JSON chat API
# ----------------------------

@bp.route("/chat", methods=["POST"])
def chat():
    payload = request.get_json(silent=True) or {}
    user_question = payload.get("user_question") or payload.get("question") or ""

    if not user_question:
        return jsonify({"error": "Missing 'user_question'"}), 400

    # Decide if this is primarily a file lookup query
    file_query = _is_file_lookup(user_question)

    # Build search terms for OneDrive
    search_terms = [user_question]

    # Try to pull suite/unit IDs like B-1209
    m = re.search(r"\b[bB]-?\d{3,5}\b", user_question)
    if m:
        search_terms.append(m.group(0))

    extra_keywords = [
        "renewal", "contract", "lease", "agreement",
        "unit", "suite", "tenant", "disclosure",
    ]
    lower_q = user_question.lower()
    for kw in extra_keywords:
        if kw in lower_q:
            search_terms.append(kw)

    # OneDrive search
    try:
        od_hits = find_files_in_onedrive(
            queries=search_terms,
            exts=[".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".md"],
            max_hits=8,
            fallback_scan=True,
            max_scan_files=2000,
        )
    except Exception:
        od_hits = []

    files_view = [
        {
            "id": f["id"],
            "name": f["name"],
            "url": f["webUrl"],
            "lastModified": f.get("lastModifiedDateTime"),
            "size": f.get("size"),
            "location": _friendly_location(f.get("parentPath", "")),
        }
        for f in (od_hits or [])
    ]

    # Re-rank files so "best" really is most relevant
    query_tokens = _extract_query_tokens(user_question)
    if files_view and query_tokens:
        files_view.sort(
            key=lambda f: _score_file_for_question(f, query_tokens, user_question),
            reverse=True,
        )

    def make_evidence(emails_raw):
        return {
            "emails_checked": emails_raw or [],
            "emails": emails_raw or [],
            "onedrive_files": files_view,
            "files": files_view,
        }

    # ------------- FILE-SEARCH PATH -------------
    if file_query:
        if files_view:
            best = files_view[0]
            best_name = best["name"]
            best_loc = best.get("location") or "location unknown"

            lines = []
            for idx, f in enumerate(files_view, start=1):
                loc = f.get("location") or "location unknown"
                lines.append(f"{idx}. {f['name']} — {loc}")

            answer_text = (
                "I looked in OneDrive for files related to your question:\n\n"
                f"“{user_question}”\n\n"
                f"I found {len(files_view)} matching file(s). "
                f"The one that looks most relevant is:\n\n"
                f"- {best_name}\n"
                f"  Location: {best_loc}\n\n"
                "Here are all of the matches and their locations:\n"
                + "\n".join(lines)
            )
        else:
            answer_text = (
                f"I searched OneDrive for files related to:\n\n"
                f"“{user_question}”\n\n"
                "but I couldn’t find anything that looks like a match. "
                "Try including more of the exact file name, the unit/ID, "
                "or other keywords that would appear in the file name or folder."
            )

        return jsonify(
            {
                "answer": answer_text,
                "mode": "file_search",
                "summary": None,
                "evidence": make_evidence([]),
            }
        ), 200

    # ------------- NON-FILE (WORKFLOW) QUESTIONS -------------

    search_ep = os.getenv("AZURE_SEARCH_ENDPOINT", "").strip()
    search_key = os.getenv("AZURE_SEARCH_KEY", "").strip()
    sop_ready = bool(search_ep and search_key and _SOP_OK)

    # Path 1: SOP RAG (preferred for workflow questions)
    if sop_ready:
        try:
            sop_answer = ask_sop_ai(user_question)
            if isinstance(sop_answer, dict) and "answer" in sop_answer:
                sop_payload = dict(sop_answer)
                evidence = sop_payload.get("evidence") or {}
                emails_raw = evidence.get("emails") or evidence.get("emails_checked") or []
                # We keep the OneDrive info but don't force new email retrieval here
                sop_payload["evidence"] = make_evidence(emails_raw)
                sop_payload.setdefault("mode", "workflow_sop")
                return jsonify(sop_payload), 200
            else:
                return jsonify(
                    {
                        "answer": str(sop_answer),
                        "summary": None,
                        "mode": "workflow_sop",
                        "evidence": make_evidence([]),
                    }
                ), 200
        except Exception as e:
            # If SOP search fails, fall back to a pure LLM workflow answer
            fallback_error = f"SOP search error: {e}. Falling back to generic workflow answer."

            try:
                # IMPORTANT: no emails used here; this is a pure workflow/SOP fallback.
                llm_answer = ask_llm(user_question, emails=[])
                answer_text = (
                    "Here’s a workflow-focused answer based on the general knowledge base:\n\n"
                    f"{llm_answer}"
                )
                return jsonify(
                    {
                        "answer": answer_text,
                        "summary": llm_answer,
                        "mode": "workflow_no_sop",
                        "evidence": make_evidence([]),
                        "note": fallback_error,
                    }
                ), 200
            except Exception as e2:
                return jsonify(
                    {"error": f"{fallback_error} | LLM error: {str(e2)}"}
                ), 500

    # Path 2: No SOP index configured
    # Decide whether this specific question is actually about emails
    if _is_email_question(user_question):
        # Email-centric question: we intentionally pull recent emails
        try:
            emails_raw = get_recent_emails_for_context(user_question)
        except Exception as e:
            return jsonify({"error": f"Graph API error: {str(e)}"}), 500

        try:
            llm_answer = ask_llm(user_question, emails_raw)
        except Exception as e:
            return jsonify({"error": f"Azure AI error: {str(e)}"}), 500

        answer_text = llm_answer

        return jsonify(
            {
                "answer": answer_text,
                "summary": llm_answer,
                "mode": "email_context",
                "evidence": make_evidence(emails_raw),
            }
        ), 200

    # Path 3: Pure workflow/Yardi/SOP-style question with NO email context
    try:
        llm_answer = ask_llm(user_question, emails=[])
    except Exception as e:
        return jsonify({"error": f"Azure AI error: {str(e)}"}), 500

    # For non-email questions, don't talk about mailbox/OneDrive unless truly needed
    return jsonify(
        {
            "answer": llm_answer,
            "summary": llm_answer,
            "mode": "workflow_only",
            "evidence": make_evidence([]),
        }
    ), 200


@bp.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok"}), 200
