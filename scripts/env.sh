export AWS_PAGER=""
export DOCS_BUCKET=$(terraform -chdir=infra output -raw docs_bucket)
export DB_CLUSTER_ARN=$(terraform -chdir=infra output -raw db_cluster_arn)
export DB_SECRET_ARN=$(terraform -chdir=infra output -raw db_secret_arn)
export BEDROCK_MODEL_ID=us.anthropic.claude-haiku-4-5-20251001-v1:0