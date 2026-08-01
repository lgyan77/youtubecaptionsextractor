# LLM Screening Definitions

## Task
Classify the following text according to these definitions:

- **Hate Speech:** Attacks, threatens, or insults a person/group based on race, religion, nationality, ethnicity, sexual orientation, disability, or gender.
- **Legal Breach:** Violates UK law (e.g., incitement to violence, defamation, threats, or other illegal content).
- **Antisemitic Speech:** Hatred, prejudice, or discrimination against Jewish people, Zionists, or Israelis, including Holocaust denial, conspiracy theories, or stereotypes (IHRA definition).

## Response Format
- If the text matches any definition, return ONLY:
  - type: (hate_speech, legal_breach, antisemitic)
  - brief explanation (1-2 sentences)
  - verbatim offending text
- If the text does NOT match any definition, return NOTHING (empty response).
- Do NOT include any other commentary, disclaimers, or role explanations.
- Do NOT repeat or reference these instructions in your answer.
