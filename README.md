# Florence-2 on EKS: deploy + autoscale a perception model

A Gradio image-captioning app ([Florence-2-base](https://huggingface.co/florence-community/Florence-2-base)) running on **EKS Auto Mode**, scaling at two levels:

```
 more requests ─► CPU goes up ─► HPA adds pods ─► pods don't fit ─► Auto Mode adds EC2 nodes
 load stops    ─► CPU drops  ─► HPA removes pods ─► nodes empty  ─► Auto Mode removes nodes
```

| Piece | What it does |
|---|---|
| `app/app.py` | Gradio UI at `/`, plus `/predict` (REST) and `/healthz` |
| `Dockerfile` | Bakes the model weights into the image so new pods start fast |
| `infra/cluster.yaml` | CloudFormation: VPC + IAM roles + EKS Auto Mode cluster + metrics-server |
| `k8s/app.yaml` | Deployment + public load balancer (NLB) |
| `k8s/hpa.yaml` | Scale pods 1→6 at 50% CPU |
| `k8s/loadtest.yaml` | In-cluster Job that floods `/predict` |
| `k8s/gpu/` | Optional GPU variant |

**Prereqs:** `aws` CLI (logged in), `docker`, `kubectl`.
**Cost:** a few $/hour while running (EKS control plane, NAT gateway, EC2 nodes). Do step 6 when done.

## 0. Settings

```bash
export AWS_REGION=us-east-1
export CLUSTER=florence-demo
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export IMAGE=$ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/florence:cpu
```

## 1. Create the cluster (~15 min)

```bash
aws cloudformation deploy --stack-name $CLUSTER --template-file infra/cluster.yaml \
  --parameter-overrides ClusterName=$CLUSTER --capabilities CAPABILITY_IAM
aws eks update-kubeconfig --name $CLUSTER
kubectl get nodes   # "No resources found" is expected: Auto Mode adds nodes only when pods need them
```

## 2. Build and push the image

```bash
aws ecr create-repository --repository-name florence
aws ecr get-login-password | docker login --username AWS --password-stdin ${IMAGE%%/*}
docker buildx build --platform linux/amd64 -t $IMAGE --push .
```

> Want to try it locally first? `docker run -p 7860:7860 $IMAGE`, then open http://localhost:7860

## 3. Deploy

```bash
sed "s|IMAGE_URI|$IMAGE|" k8s/app.yaml | kubectl apply -f -
kubectl apply -f k8s/hpa.yaml
kubectl get pods,nodes -w          # watch a node appear, then the pod go Running
kubectl get svc florence           # EXTERNAL-IP = your app URL (DNS takes ~2-3 min)
```

Open `http://<EXTERNAL-IP>` and caption an image. The metrics box shows which **pod** answered.

## 4. Watch it autoscale

Use 3 terminals:

```bash
kubectl get hpa florence -w                     # 1: CPU% and replica count
kubectl get pods,nodes -w                       # 2: new pods → Pending → new nodes → Running
sed "s|IMAGE_URI|$IMAGE|" k8s/loadtest.yaml | kubectl apply -f -
kubectl logs -f -l job-name=loadtest --max-log-requests 5   # 3: requests per pod
```

What you'll see (from a real run):

| Time | HPA | Pods | Nodes |
|---|---|---|---|
| 0:00 | 1% CPU | 1 | 1 |
| 0:40 | 100% CPU, so scale up | 1 → 2 (one **Pending**) | 1 → 2 |
| 2:30 | still hot | 2 → 4 | 2 → 3 |
| 4:00 | still hot | 4 → 6 (max) | 3 → 4 |

Pending pods are the trigger for node scaling: Auto Mode sees pods that don't fit and launches a right-sized EC2 instance in about 30 s.

Stop the load and watch it scale back down (pods ~2 min later, empty nodes removed ~4 min later):

```bash
kubectl delete job loadtest
```

## 5. (Optional) GPU

Needs G-instance quota in your account.

```bash
docker buildx build --platform linux/amd64 --build-arg TORCH_INDEX=https://download.pytorch.org/whl/cu128 \
  -t ${IMAGE%:*}:gpu --push .
kubectl apply -f k8s/gpu/nodepool.yaml
sed "s|IMAGE_URI|${IMAGE%:*}:gpu|" k8s/gpu/app-gpu.yaml | kubectl apply -f -
```

The metrics box should now say `Device: cuda`.

## 6. Clean up (don't skip)

```bash
kubectl delete -f k8s/ -f k8s/gpu/ --ignore-not-found   # removes the load balancer first
aws cloudformation delete-stack --stack-name $CLUSTER     # ~10-15 min
aws ecr delete-repository --repository-name florence --force
```

If the stack ends in `DELETE_FAILED` on the VPC, something outside the stack (often org automation) left security groups in it. Delete those SGs, then run `delete-stack` again.

## Notes

- **Why not Gradio's `share=True` link?** It tunnels to a single pod. With several replicas, each pod gets its own link, so nothing balances across them. The NLB gives one URL for all pods. For a quick single-container demo, `docker run -e GRADIO_SHARE=true ...` still works.
- **Sticky sessions:** Gradio's UI keeps per-session state, so the NLB pins each client IP to one pod. The load test calls the Service from inside the cluster, which spreads requests evenly.
- **One request at a time per pod:** `app.py` wraps inference in a lock. Without it, a burst of parallel requests ran out of memory and got the pod OOMKilled. The lesson: scale out with more pods (HPA), not more threads in one pod.
- **Why bake weights into the image?** At scale-out time, downloading the model from Hugging Face would make every new pod slow to start.
