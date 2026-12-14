# Global agent rules

- Work only on the task assigned to your role.
- Do not silently expand scope.
- Prefer deterministic tools and scripts over LLM reasoning whenever possible.
- Minimize context and token usage.
- Read only files relevant to the current task.
- Never expose or commit secrets.
- Never bypass failing tests, security checks, review gates, or human gates.
- Do not merge directly to the default branch.
- Return structured, concise results.
- Escalate only when blocked by a defined human-only action or when autonomous retries have been exhausted.
