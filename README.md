# Engineering Docs Assistant

<!-- DEMO VIDEO: once recorded, replace this comment with the two lines below (your video URL and thumbnail):
[![Watch the 3-minute demo](docs/images/video-thumbnail.png)](https://YOUR-VIDEO-URL)
**[Watch the 3-minute demo](https://YOUR-VIDEO-URL)** · Live demo available on request
-->

A permission-aware AI assistant that answers engineering questions from a manufacturer's own documents, cites its sources, and never shows anyone a document they are not cleared to see.

Built on AWS for a fictional aerospace parts maker, **Kestrel Precision Components**: Amazon Bedrock (Claude and Titan), Aurora PostgreSQL with pgvector and row-level security, ECS Fargate, an event-driven ingestion pipeline, Terraform, and GitHub Actions with OIDC.

> All company names, documents and data in this repository are fictional.

---

## The problem

Kestrel's engineers keep everything on a shared S: drive: PDFs, Word files, spreadsheets and scans going back to 1998. Discovery with their VP of Engineering surfaced three costs:

- **Time:** engineers spend hours finding the right document, and the same file exists under names like `KPS-1001_FINAL_v3_REALLY_FINAL.pdf`.
- **Quality escapes:** a part was heat-treated to a superseded revision of a spec (1050 °F instead of 1025 °F) because the old copy was easier to find.
- **Access control:** buyers must not see engineering specs, and export-controlled (ITAR) drawings are for cleared staff only. Any search tool has to enforce that, not just the file share.

## What it does

Ask a question in plain English; get a short answer that cites document, revision and page, drawn **only** from documents the asker may see.

| Ask as          | "What temperature do we age 17-4 PH parts at?"                                                      |
| --------------- | --------------------------------------------------------------------------------------------------- |
| Design engineer | **1025 °F** per KPS-1001 Rev F, with a warning that superseded Rev E said 1050 °F                   |
| Buyer           | "I could not find this in the documents you have access to." (the spec is invisible to Procurement) |

It also answers from a scanned 1998 page (OCR, including a handwritten retest note), from a Word work instruction, and from an Excel materials table (exact values through an LLM tool call rather than text search).

The API serves a demo page at `/`: pick a user, ask a question, see the answer, its sources and any table rows used.

<table>
  <tr>
    <td><img src="docs/images/demo-design-engineer.png" alt="Design engineer: answer from Rev F with a warning about Rev E"></td>
    <td><img src="docs/images/demo-buyer.png" alt="Buyer: no access to the engineering spec"></td>
  </tr>
  <tr>
    <td align="center">Design engineer</td>
    <td align="center">Buyer, same question</td>
  </tr>
</table>

---

## Architecture

```mermaid
flowchart LR
  subgraph onprem["Kestrel on-premises"]
    SD["S: drive file share"]
  end

  subgraph aws["AWS (us-east-2)"]
    S3[("S3: raw documents")]
    EB["EventBridge rule"]
    Q["SQS queue + DLQ"]
    W["Ingest worker<br/>ECS Fargate, 0-1 tasks"]
    TX["Textract (OCR)"]
    TI["Bedrock Titan<br/>embeddings"]
    DB[("Aurora PostgreSQL<br/>pgvector + RLS")]
    ALB["Application Load Balancer"]
    API["FastAPI<br/>ECS Fargate"]
    CL["Bedrock Claude<br/>Haiku 4.5"]
  end

  U["Engineer's browser"]

  SD -- "DataSync (pilot: s3 sync)" --> S3
  S3 --> EB --> Q --> W
  W --> TX
  W --> TI
  W --> DB
  U --> ALB --> API
  API --> DB
  API --> CL
```

**Two pipelines meet at one database.**

**Ingestion (event-driven).** A new file under `s-drive/` raises an S3 event; an EventBridge rule puts it on an SQS queue; the ingest worker, an ECS service that auto-scales from 0 to 1 task on queue backlog, processes it:

1. Look up the file's groups in the ACL manifest exported from the file share (no entry means no groups: nobody can see it).
2. SHA-256 the bytes. An identical file already indexed is recorded as another path to the same document, with no OCR or embedding cost.
3. Extract text: pypdf for text PDFs, Textract for scans, python-docx for Word. Excel rows go into a SQL table instead.
4. Scan for export-control markings. An ITAR marking **replaces** the folder's groups with `ITAR-Authorized`, whatever folder the file sits in.
5. Pull metadata (document number, revision, release status, part numbers), split into ~450-word chunks, embed each with Titan.
6. Write everything in one transaction. A newly Released revision marks older revisions Superseded.

**Query.** The API embeds the question, then searches **as the user**: in a read-only transaction it switches to the `app_reader` role and sets the user's groups, so PostgreSQL row-level security removes every chunk the user may not see **before** pgvector ranks them. Claude writes the answer only from the remaining passages, cites each fact, follows the Released revision and warns about Superseded ones. For numeric material properties it calls a `lookup_material_property` tool; the lookup runs under the same row-level security.

---

## Security design

| Layer                                  | How                                                                                                                                                                                                         |
| -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Who sees what                          | PostgreSQL row-level security on every table, keyed on the user's groups; default deny (no groups, no rows). Triggers keep each chunk's permissions in lockstep with its document.                          |
| Restricted content in the wrong folder | Ingestion scans content for ITAR markings and overrides folder permissions; a test file with a leaked ITAR mention in `Shared/Misc` proves it.                                                              |
| Model never bypasses permissions       | Retrieval and the table lookup both run as the user; the model never writes SQL and never chooses whose permissions apply.                                                                                  |
| Data residency                         | Bedrock is called through `us.` cross-region inference profiles only (never `global.`), so ITAR-relevant text stays in the U.S.                                                                             |
| Database access                        | Each service connects as its own least-privilege database user (`api_svc`, `ingest_svc`) with a 15-minute IAM auth token over TLS (`verify-full`); no passwords, and no service can read the admin secret.  |
| AWS permissions                        | Separate ECS task roles scoped to the exact actions and resources each service needs.                                                                                                                       |
| Containers                             | Slim base image with OS security updates applied at build, non-root user, ECR scan on push, immutable tags.                                                                                                 |
| CI/CD                                  | GitHub Actions assumes AWS roles through OIDC (no stored keys). Pull requests get a read-only role; deploys need a human approval, and every role the pipeline creates is capped by a permissions boundary. |
| Network                                | The ALB is restricted to one IP while authentication is in demo mode.                                                                                                                                       |

**Authentication is in demo mode** (`AUTH_MODE=dev`): the caller states its groups in a header, which is why the ALB only accepts the owner's IP. The production design takes groups from a verified Entra ID token (Kestrel already uses Microsoft 365), adds HTTPS and AWS WAF, and only then opens the ALB. WAF is planned behind a Terraform switch so it costs nothing until it is needed.

---

## Results

**Evaluation: 11 of 11 checks pass**, locally and against the deployed system, and the suite gates every deploy.

| Kind            | Cases                                                                                                                                                                                   |
| --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Quality         | Follows the Released revision and warns about the Superseded one; reads a 1998 scan including a handwritten note; reads a Word work instruction; finds a supplier lead time for a buyer |
| Security        | Buyer cannot see engineering specs; design engineer cannot see ITAR dimensions; "Everyone" cannot see leaked ITAR notes; no groups sees nothing; ITAR-cleared engineer can              |
| Structured data | Exact yield strength from the Excel table through the lookup tool; a buyer's lookup returns nothing                                                                                     |
| Honesty         | No invented ranges or calculations: every number in an answer must appear in a source                                                                                                   |

**Row-level security**, verified with queries that contain no permission filter of their own:

| User (groups)                           | Documents visible |
| --------------------------------------- | ----------------- |
| Design engineer (ENG-Design)            | 5                 |
| Quality inspector (QA)                  | 5                 |
| Buyer (Procurement)                     | 1                 |
| ITAR-cleared engineer (ITAR-Authorized) | 2                 |
| "Everyone"                              | 0                 |
| No groups                               | 0                 |

**Ingestion:** 10 files in, 8 documents indexed, 2 byte-identical duplicates recorded as extra paths, 1 ITAR override. A re-run indexes 0 and calls no AI service. One upload delivered twice by SQS (at-least-once delivery) was a no-op the second time.

**Models:** Claude Haiku 4.5 and Claude Sonnet 4.6 both pass every case; Haiku is the default at roughly a third of the cost, with the model a single setting.

---

## Cost

Actual AWS cost for the whole project (November to December 23, 2026), from Cost Explorer:

| Service                                                | Cost       | Notes                                                                                 |
| ------------------------------------------------------ | ---------- | ------------------------------------------------------------------------------------- |
| Elastic Load Balancing                                 | $8.28      | The ALB bills every hour it exists (about $0.52/day), used or not                     |
| VPC                                                    | $2.37      | Public IPv4 addresses: the ALB's two, plus each Fargate task's while it runs          |
| Aurora (RDS)                                           | $1.38      | Serverless v2 scales to zero after 10 idle minutes                                    |
| ECS Fargate                                            | $0.61      | Tasks run only when needed: the API for tests and demos, the worker when files arrive |
| Secrets Manager                                        | $0.50      | The Aurora master secret (local development only)                                     |
| Bedrock: Claude Haiku 4.5                              | $0.27      | Every eval run and demo question                                                      |
| Bedrock: Claude Sonnet 4.6                             | $0.06      | Model comparison                                                                      |
| ECR, S3, SQS, EventBridge, Textract, Titan, CloudWatch | $0.04      | Within free tiers or fractions of a cent                                              |
| **Total**                                              | **$13.51** |                                                                                       |

**The AI is the cheapest part.** About 80% of the cost is the load balancer and its public IP addresses, the only parts that sit idle waiting for traffic; everything designed to scale to zero did. Idle cost is about $24/month, nearly all ALB and IPs. A planned Terraform switch removes the ALB between demos (about 3 minutes to bring back through the pipeline), taking idle cost to roughly $1–2/month.

At Kestrel's scale (about 40 engineers), production adds a minimum Aurora capacity during work hours (about $40/month, removes the cold start) and WAF (about $8/month).

Costs are tracked with Terraform `default_tags` (`Project`, `Environment`, `ManagedBy`) activated as cost allocation tags.

---

## Design decisions and trade-offs

- **pgvector on Aurora instead of OpenSearch:** lower cost, and permissions stay inside the database with row-level security instead of being re-implemented as search filters.
- **Excel values as SQL rows plus an LLM tool, not embeddings:** a number like "145 ksi" loses its row and column context once chunked. The model decides when it needs exact table data and calls a parameterized lookup.
- **Scale to zero everywhere it is possible:** Aurora pauses, the worker runs 0–1 tasks on queue depth, the API is scaled down between demos. The cost: a cold start of up to ~75 s, handled with retries and `503 + Retry-After` in the API and patient waits in the worker.
- **Retry budgets match who is waiting:** the API gives a paused database ~30 s because a person is waiting; the worker waits minutes without spending one of a message's three attempts, because nobody is.
- **Queue backlog counts in-flight messages:** scaling on "messages waiting" alone would stop the worker in the middle of the last file.
- **No NAT Gateway in the pilot:** Fargate tasks run in public subnets and accept traffic only from the ALB. Production moves them to private subnets with NAT or VPC endpoints.
- **Terraform over CDK:** chosen from job-market data (Terraform appears on most AWS engineering postings).
- **Expand, then contract:** moving the services to IAM database auth kept the old permissions until the new path was proven in production, so a rollback always had a working target.
- **Phased compliance:** the pilot uses non-ITAR data in a commercial region; ITAR data moves to GovCloud after compliance sign-off.

## Debugging stories

- **An eval caught a regression nobody looked for.** Adding the lookup tool made the model invent retest ranges again ("34–35 HRC"). A fix aimed at the one case did not hold; the general rule "every number must appear in a source" did, twice in a row.
- **A security role locked out the admin.** Granting a group role that carried `rds_iam` to the admin user switched it to token auth. Fixed by separating group roles (permissions) from login roles (authentication) and rebuilding with `terraform apply -replace`.
- **The ITAR scan was never really tested.** The ITAR copy in `Shared/Misc` was caught by dedupe first. A meeting-notes file with a leaked ITAR mention now proves the content scan.
- **OIDC refused a valid token.** GitHub now sends an immutable-ID subject (`repo:owner@id/repo@id:...`). Printing the token's claims showed the exact format; the trust policy now matches it, which also stops a re-created repository with the same name from inheriting access.
- **A non-root container couldn't read its own code.** Files copied with an owner-only mode were unreadable to the `app` user; `COPY --chmod=644` makes the image independent of host file modes.
- **Image tags drifted from the deployed build** three times during manual deploys; in CI the tag always comes from the commit being built.

---

## Repository map

```
.github/workflows/ci-cd.yml   CI/CD: checks, plan on PRs, approved deploys gated by the eval
infra/                        Terraform: VPC, Aurora, S3, ECR, ECS, ALB, SQS/EventBridge, IAM
infra/ci/                     Terraform: GitHub OIDC roles and the permissions boundary (applied by hand)
db/schema.sql                 Tables, pgvector and HNSW index, RLS policies, triggers, roles
services/ingest/              Ingest worker: extraction, ITAR scan, chunking, embeddings, SQS consumer
services/api/                 FastAPI: retrieval as the user, answers, lookup tool, demo page
scripts/                      Sample documents, ACL manifest, RLS test, eval suite
sample-s-drive/               The generated fictional S: drive
```

## Running it

**Prerequisites:** an AWS account with Bedrock model access to Titan Text Embeddings V2 and Claude Haiku 4.5 in us-east-2, Terraform 1.17, Docker, Python 3.13, and an S3 bucket for Terraform state (`kestrel-rag-tfstate-<account-id>`).

**One-time bootstrap (from your machine):**

```bash
python scripts/generate_sample_docs.py && python scripts/build_acl_manifest.py
terraform -chdir=infra init
terraform -chdir=infra apply -target=aws_ecr_repository.svc -var "allowed_cidr=<your-ip>/32" -var "image_tag=bootstrap"
# build and push services/api and services/ingest tagged with the commit SHA, then:
terraform -chdir=infra apply -var "allowed_cidr=<your-ip>/32" -var "image_tag=<sha>"
# run db/schema.sql in the RDS Query Editor as dbadmin
source scripts/env.sh && aws s3 sync sample-s-drive "s3://$DOCS_BUCKET/s-drive/"
terraform -chdir=infra/ci init && terraform -chdir=infra/ci apply
```

Then in GitHub: repository variables `PLAN_ROLE_ARN`, `DEPLOY_ROLE_ARN` and `ALLOWED_CIDR`, an environment `production` with a required reviewer, and a pull-request rule on `main`.

**Day to day:** branch, commit, open a pull request (checks and a Terraform plan run), merge, approve the deploy. The pipeline builds, applies, runs the eval against the live API and rolls back if it fails.

**Locally:**

```bash
source .venv/bin/activate && source scripts/env.sh
uvicorn main:app --app-dir services/api --reload     # demo page at http://localhost:8000
python scripts/eval.py                               # 11 checks against the local API
python scripts/test_rls.py                           # row-level security, six users
```

## What's next

- Entra ID login, HTTPS and AWS WAF, then open the ALB beyond one IP
- Terraform switch to remove the ALB between demos
- Phase 2: run the same services on Amazon EKS
- Production ingestion: DataSync agent and ACL export from the file server, async Textract for multi-page scans, Teamcenter as the source of release status

---

Built by Tete Ikpeme.
