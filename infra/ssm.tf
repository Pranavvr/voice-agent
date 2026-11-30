resource "aws_ssm_parameter" "openai_api_key" {
  name  = "/${var.project_name}/OPENAI_API_KEY"
  type  = "SecureString"
  value = var.openai_api_key
}

resource "aws_ssm_parameter" "tavily_api_key" {
  name  = "/${var.project_name}/TAVILY_API_KEY"
  type  = "SecureString"
  value = var.tavily_api_key
}

# Signs session tokens (backend/app/auth.py). Generated once and kept in state,
# so tokens survive task restarts and visitors keep their history.
resource "random_password" "session_secret" {
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "session_secret" {
  name  = "/${var.project_name}/SESSION_SECRET"
  type  = "SecureString"
  value = random_password.session_secret.result
}

# Every session spends OpenAI Realtime credit, so a public URL is gated.
resource "aws_ssm_parameter" "demo_passcode" {
  name  = "/${var.project_name}/DEMO_PASSCODE"
  type  = "SecureString"
  value = var.demo_passcode
}
