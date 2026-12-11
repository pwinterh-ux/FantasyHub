# Perkfolio Connect backlog

- **Rewards details card identity.** Investigate intermittent card identification failures on Chase rewards transaction detail pages. Explicit manual selection remains the fallback when the displayed data is valid and the identity is missing.
- **United redemption summary.** Obtain a sanitized example and verify extraction against the displayed United MileagePlus redemption layout.
- **Ink Unlimited earn rates.** Support percentage-formatted descriptions such as `1.5% earn` and validate their meaning against issuer-displayed values.
- **Merchant aliases.** Evaluate additional conservative aliases, including ChatGPT and OpenAI, with tests for ambiguous same-day purchases.
- **Masked airline ticket evidence.** Evaluate unique masked ticket references as additional evidence while preserving each purchase occurrence and keeping ambiguous proposals for review.
- **United airline transaction matching.** Revisit remaining discrepancies from owner testing with sanitized evidence.
- **Legacy rewards paste.** Investigate occurrence interoperability between older paste imports and Connect, as recorded in PR #60.
- **Additional issuers.** Defer Capital One and other issuer support.
