# Architecture

Upload -> validate -> scan -> Gemini translation + mappings -> deterministic test cases -> compile/run COBOL -> run Python -> compare exit code/stdout -> review/report.

Gemini generates candidate code; it does not decide support, expected outputs or verification verdicts. The scanner and comparator must be deterministic. Never execute uploaded code directly on the host. Containers are an isolation layer, not a complete security guarantee.
