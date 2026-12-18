# System diagram

The diagrams are Mermaid, so they render on GitHub.

## Upload, processing, indexing and chat, with firm and client boundaries

```mermaid
flowchart LR
  subgraph Browser
    UI[Web UI<br/>active firm + client shown]
  end

  subgraph API["API (stateless)"]
    AUTH[Session → caller<br/>firm from session only]
    ACL{{require_client / require_document<br/>404 other firm · 403 not assigned}}
    UP[Upload: sniff type, size,<br/>sha256, dedup per client]
    CHAT[Chat: per user + client session]
  end

  subgraph Store["Storage (every row: firm_id, client_id)"]
    FILES[(Files<br/>/firm/client/doc/)]
    DB[(Metadata DB<br/>documents · jobs · events<br/>extractions · parties · line items)]
    IDX[(Search units + FTS5<br/>read only where status = ready)]
    CACHE[(Answer cache<br/>key: firm, client, question,<br/>filter, generation, versions)]
  end

  subgraph Workers["Workers (fair across firms)"]
    CLAIM[Claim: firm served longest ago,<br/>per-firm cap, global OCR slots]
    EXT[Extract<br/>text layer · OCR · layout<br/>fields · tables · checks]
    IND[Index<br/>sentences · clauses · rows<br/>→ ready, generation + 1]
  end

  UI -->|cookie| AUTH --> ACL
  ACL --> UP
  ACL --> CHAT
  UP -->|bytes| FILES
  UP -->|document queued + extract job| DB
  UP -->|202 + document id| UI
  CLAIM --> DB
  CLAIM --> EXT
  EXT -->|read| FILES
  EXT -->|extraction JSON, parties, items<br/>one transaction| DB
  EXT -->|index job| DB
  IND -->|delete + insert units<br/>one transaction| IDX
  IND -->|status ready, generation + 1| DB
  CHAT -->|lookup| CACHE
  CHAT -->|miss: facts| DB
  CHAT -->|miss: BM25 + re-rank| IDX
  CHAT -->|answer + citations| UI
  UI -->|citation link → page image + box| ACL
```

## Tenancy model

```mermaid
flowchart TB
  F1[Firm A] --> C1[Juniper Transit]
  F1 --> C2[Meridian Venue Works]
  F1 --> C3[Cedar Fulfilment]
  F2[Firm B] --> C4[Pine Studio]
  U1[Owner / admin] -. all clients .-> F1
  U2[Accountant Maya] -. assigned .-> C1
  U2 -. assigned .-> C3
  U3[Accountant Dev] -. assigned .-> C2
  U4[Client user] -. bound to one .-> C1
  U5[Solo owner] -. all clients .-> F2
```

## Document states

```mermaid
stateDiagram-v2
  [*] --> Queued: upload accepted (202)
  Queued --> Processing: worker claims extract
  Processing --> Queued: extract done → index queued
  Processing --> Queued: transient error, attempts < 3 (backoff)
  Processing --> Failed: unreadable file (extract, not retryable)
  Processing --> Failed: attempts exhausted (extract or index, retryable)
  Processing --> Ready: index done (generation + 1)
  Failed --> Queued: manual retry (retryable only)
  Ready --> [*]
```
