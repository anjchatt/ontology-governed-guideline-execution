# Authorship

Anjan Chatterjee designed the method, the database stages and the evaluation, ran every step, and checked the results reported in the manuscript.

Generative AI tools were used to assist with organizing research documentation and manuscript content. The author was responsible for the research design, methodology, implementation, validation, analysis, and final manuscript.

At run time the pipeline itself calls an Azure OpenAI GPT-4.1 mini deployment in two places only: guideline extraction (step 01, output reviewed before use) and explanation wording (step 30, output checked by a deterministic verifier). Prompts are in `docs/prompts/PROMPTS.md`.

This statement matches the AI-use disclosure in the manuscript.
