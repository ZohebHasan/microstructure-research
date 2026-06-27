#!/bin/bash
# Quick SSH into the trading server
ssh -i "${SSH_KEY:-$HOME/.ssh/your-key.pem}" ubuntu@${EC2_IP}
