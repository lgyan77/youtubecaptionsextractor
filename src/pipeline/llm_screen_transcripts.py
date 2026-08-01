import os
from dotenv import load_dotenv
load_dotenv()
import json
from pathlib import Path
import requests
from transformers import AutoTokenizer

# CONFIGURATION
TRANSCRIPTS_DIR = Path("data/transcripts")
REPORTS_DIR = Path("data/llm_reports")
DEFINITIONS_FILE = Path("config/llm_screening_definitions.md")
SUMMARY_FILE = REPORTS_DIR / "summary.json"

# Perplexity API endpoint and key
PERPLEXITY_API_URL = "https://api.perplexity.ai/chat/completions"
PERPLEXITY_API_KEY = os.environ.get("PERPLEXITY_API_KEY")
PERPLEXITY_MODEL = "sonar-reasoning-pro"

# GLOBAL: Maximum tokens for Perplexity sonar-reasoning-pro (input + output)
# Check https://docs.perplexity.ai/reference/chat-completions for updates
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", 8192))

# Tokenizer setup (using GPT-2 as a generic tokenizer; replace with Perplexity's if available)
tokenizer = AutoTokenizer.from_pretrained("gpt2")

# Helper: load definitions
with open(DEFINITIONS_FILE, encoding="utf-8") as f:
    definitions = f.read()

def count_tokens(text):
    return len(tokenizer.encode(text))

def split_segment(segment, definitions, max_tokens=MAX_TOKENS):
    base_tokens = count_tokens(definitions)
    seg_tokens = count_tokens(segment)
    if base_tokens + seg_tokens <= max_tokens:
        return [segment]
    # Split by paragraph, then by sentence if needed
    paras = segment.split('\n\n')
    chunks = []
    current = ""
    for para in paras:
        if count_tokens(definitions + current + para) < max_tokens:
            current += para + "\n\n"
        else:
            if current:
                chunks.append(current.strip())
            # If a single paragraph is too long, split by sentence
            if count_tokens(definitions + para) >= max_tokens:
                sentences = para.split('. ')
                sent_chunk = ""
                for sent in sentences:
                    if count_tokens(definitions + sent_chunk + sent) < max_tokens:
                        sent_chunk += sent + '. '
                    else:
                        if sent_chunk:
                            chunks.append(sent_chunk.strip())
                        sent_chunk = sent + '. '
                if sent_chunk:
                    chunks.append(sent_chunk.strip())
                current = ""
            else:
                current = para + "\n\n"
    if current:
        chunks.append(current.strip())
    return chunks

# Helper: get video URL from transcript JSON (if present)
def get_video_url(transcript_json):
    return transcript_json.get("video_url") or transcript_json.get("video", {}).get("url")

def screen_text_with_perplexity(text, definitions, max_tokens=1024):
    if not PERPLEXITY_API_KEY:
        raise RuntimeError("Perplexity API key not set. Set PERPLEXITY_API_KEY in your environment.")
    prompt = f"""
Classify the following text according to the definitions below.

{definitions}

Text:
{text}
"""
    headers = {
        "Authorization": f"Bearer {PERPLEXITY_API_KEY}",
        "Content-Type": "application/json"
    }
    data = {
        "model": PERPLEXITY_MODEL,
        "messages": [
            {"role": "user", "content": prompt}
        ],
        "max_tokens": max_tokens
    }
    response = requests.post(PERPLEXITY_API_URL, headers=headers, json=data, timeout=60)
    response.raise_for_status()
    result = response.json()
    content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
    return content.strip()

def main():
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    transcript_files = sorted(TRANSCRIPTS_DIR.glob("*.json"))
    summary = {"flagged": [], "none_found": True}
    for transcript_path in transcript_files:
        with open(transcript_path, encoding="utf-8") as f:
            transcript = json.load(f)
        video_url = get_video_url(transcript)
        file_name = transcript_path.name
        for seg in transcript.get("segments", []):
            text = seg.get("text") or seg.get("word") or ""
            if not text.strip():
                continue
            # Token-aware splitting
            chunks = split_segment(text, definitions, max_tokens=MAX_TOKENS-1024)  # leave room for response
            for chunk in chunks:
                try:
                    result = screen_text_with_perplexity(chunk, definitions, max_tokens=MAX_TOKENS//8)  # e.g. 1024 for response
                except Exception as e:
                    print(f"Error screening {file_name} [{seg.get('start',0)}-{seg.get('end',0)}]: {e}")
                    continue
                if result and "NONE FOUND" not in result.upper():
                    summary["flagged"].append({
                        "transcript_file": file_name,
                        "video_url": video_url,
                        "timestamp": {
                            "start": seg.get("start"),
                            "end": seg.get("end")
                        },
                        "verbatim": chunk,
                        "llm_result": result
                    })
                    summary["none_found"] = False
    if summary["none_found"]:
        print("No hate speech, legal breaches, or antisemitic speech found in any transcript.")
    else:
        print(f"Flagged {len(summary['flagged'])} segment(s) for review.")
    summary_report = {
        "flagged": summary["flagged"],
        "none_found": summary["none_found"],
        "statement": (
            "No hate speech, legal breaches, or antisemitic speech found in any transcript."
            if summary["none_found"]
            else f"Flagged {len(summary['flagged'])} segment(s) for review."
        )
    }
    with open(SUMMARY_FILE, "w", encoding="utf-8") as f:
        json.dump(summary_report, f, ensure_ascii=False, indent=2)
    print(f"Screening complete. Summary written to {SUMMARY_FILE}")
    # Open the summary file for user review
    try:
        import subprocess
        subprocess.run(["open", str(SUMMARY_FILE)], check=False)
    except Exception:
        print(f"Please open {SUMMARY_FILE} manually to review results.")

if __name__ == "__main__":
    main()

