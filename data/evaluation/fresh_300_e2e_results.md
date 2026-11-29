# Fresh-message end-to-end results

On November 29, 2026, the gateway processed all 300 messages from the [PR #162 input CSV at commit 26e2a8d](https://github.com/sv642-hub/app-assignment-1/blob/26e2a8d586cfc72b80c18bc2a56811d3e8fa377d/data/evaluation/fresh_messages_draft.csv). Only the message text was sent to the chat endpoint. Two preliminary smoke requests verified both Qwen backends and are excluded from the [results CSV](fresh_300_e2e_results.csv).

All 300 requests returned HTTP 200, a nonempty reply, and a distinct request ID. Every trace recorded real Jev routing, a real Qwen backend, and settings version `settings-74a8e1858d8c`. Qwen3-1.7B served 225 messages and Qwen3-4B served 75.

| Message group | Predicted intent matched draft label | Agreement |
|---|---:|---:|
| In-scope banking | 157/270 | 58.1% |
| Vague (expected unknown) | 15/15 | 100.0% |
| Off-topic (expected unknown) | 14/15 | 93.3% |
| Overall | 186/300 | 62.0% |

The format check passed for 299 replies. For `fresh-170`, the gateway recorded `unknown_policy_facts` and returned a format fallback. All cases count in the table, including that fallback. The labels come from the AI-generated draft. Reply quality was not graded in this run.
