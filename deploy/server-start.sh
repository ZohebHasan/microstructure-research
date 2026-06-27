#!/bin/bash
# Start the trading server EC2 instance and wait for it to be ready
INSTANCE_ID="${INSTANCE_ID}"
IP="${EC2_IP}"
KEY="${SSH_KEY:-$HOME/.ssh/your-key.pem}"

echo "Starting trading server..."
aws ec2 start-instances --instance-ids $INSTANCE_ID --region us-east-1 --output text --query 'StartingInstances[0].CurrentState.Name'

echo "Waiting for instance to be running..."
aws ec2 wait instance-running --instance-ids $INSTANCE_ID --region us-east-1
echo "Instance running."

echo "Waiting for SSH..."
for i in $(seq 1 30); do
    if ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 -i $KEY ubuntu@$IP "echo ready" 2>/dev/null; then
        break
    fi
    sleep 2
done

echo ""
echo "Trading server is UP"
echo "  SSH:       ssh -i $KEY ubuntu@$IP"
echo "  Dashboard: http://$IP:8000"
echo ""
echo "IB Gateway will auto-start. Set your IBKR credentials first:"
echo "  ssh -i $KEY ubuntu@$IP 'sudo nano /opt/ibc/config.ini'"
