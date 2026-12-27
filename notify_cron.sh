#!/bin/bash
# Deprecated compatibility alias: job updates only.
# WhatsApp alerts run separately via whatsapp_cron.sh using each user's settings.
exec bash "$(dirname "$0")/job_cron.sh"
