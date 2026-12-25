resource "aws_db_subnet_group" "main" {
  name       = "ledgerpay"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier             = "ledgerpay"
  engine                 = "postgres"
  engine_version         = "16"
  instance_class         = var.db_instance_class
  allocated_storage      = var.db_allocated_storage_gb
  storage_type           = "gp3"
  storage_encrypted      = true
  db_name                = "ledgerpay"
  username               = "ledgerpay"
  password               = random_password.db.result
  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false
  multi_az               = false # single AZ on purpose (cost); see ADR 002

  backup_retention_period = 1
  # Demo environment that is destroyed when not in use. A real one would keep a final snapshot.
  skip_final_snapshot = true
  deletion_protection = false
  apply_immediately   = true
}
