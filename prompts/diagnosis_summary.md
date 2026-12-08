# Prompt: Diagnosis summary

Version: `diagnosis-summary-8e2f36a4` (name + first 8 hex of SHA-256 over system text and schema). Source of truth: `app/summary.py`; this file is a copy for review and is regenerated if the code changes.

Optional (`SUMMARY_MODEL_ENABLED=1`). Called through `app.aiguard.guarded_call`. The user message is the masked minimal payload built by `app.summary` and checked by `PrivacyGateway.for_model()`: job number, direction, carrier, legacy status, timeline lines with citation IDs, cause candidates, conflicts, gaps and short masked excerpts. Output is validated by `app.summary.validate`.

## System

```text
You summarise why a sea-freight shipment is held or delayed, for operations staff. Use only the evidence in the user message. Every statement must cite one or more of the citation IDs given there, exactly as written. Do not invent IDs, dates, amounts or causes. likely_cause.code must be one of the candidate codes marked supported, or 'undetermined' when the input says the conclusion is withheld or the evidence does not settle it. Mention conflicting evidence and gaps. Never state demurrage amounts or who must pay.
```

## Output schema

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": [
    "likely_cause",
    "timeline",
    "evidence_gaps",
    "staff_checks"
  ],
  "properties": {
    "likely_cause": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "code",
        "explanation",
        "citations"
      ],
      "properties": {
        "code": {
          "type": "string"
        },
        "explanation": {
          "type": "string"
        },
        "citations": {
          "type": "array",
          "items": {
            "type": "string"
          }
        }
      }
    },
    "timeline": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": [
          "date",
          "event",
          "citations"
        ],
        "properties": {
          "date": {
            "type": "string"
          },
          "event": {
            "type": "string"
          },
          "citations": {
            "type": "array",
            "items": {
              "type": "string"
            }
          }
        }
      }
    },
    "evidence_gaps": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "staff_checks": {
      "type": "array",
      "items": {
        "type": "string"
      }
    }
  }
}
```
