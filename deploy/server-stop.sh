#!/bin/bash
# Stop the trading server EC2 instance
INSTANCE_ID="${INSTANCE_ID}"

echo "Stopping trading server..."
aws ec2 stop-instances --instance-ids $INSTANCE_ID --region us-east-1 --output text --query 'StoppingInstances[0].CurrentState.Name'
echo "Instance stopping. No charges while stopped."
