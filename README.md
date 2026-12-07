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

**Prereqs:** `aws` CLI (logged in), `docker` (running), `kubectl`.
**Cost:** a few $/hour while running (EKS control plane, NAT gateway, EC2 nodes). Do step 7 when done.
**Time:** setup ~20 min (steps 1–2, do it ahead of time), live demo ~15 min (steps 3–6), teardown ~15 min.

## 0. Settings (run in every new terminal)

```bash
export AWS_REGION=us-east-1
export CLUSTER=florence-demo
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export IMAGE=$ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/florence:cpu
```

## 1. Create the cluster (~15 min, do ahead of time)

```bash
aws cloudformation deploy --stack-name $CLUSTER --template-file infra/cluster.yaml \
  --parameter-overrides ClusterName=$CLUSTER --capabilities CAPABILITY_IAM
aws eks update-kubeconfig --name $CLUSTER
kubectl get nodes   # "No resources found" is expected: Auto Mode adds nodes only when pods need them
```

## 2. Build and push the image (~3 min, do ahead of time)

```bash
aws ecr create-repository --repository-name florence
aws ecr get-login-password | docker login --username AWS --password-stdin ${IMAGE%%/*}
docker buildx build --platform linux/amd64 -t $IMAGE --push .
```

> Want to try it locally first? `docker run -p 7860:7860 $IMAGE`, then open http://localhost:7860

## 3. Deploy and watch it come up (~1 min)

Open two terminals side by side:

```bash
# Terminal A: pods and nodes, with each node's instance type
kubectl get pods,nodes -L node.kubernetes.io/instance-type -w
```

```bash
# Terminal B: deploy
sed "s|IMAGE_URI|$IMAGE|" k8s/app.yaml | kubectl apply -f -
kubectl apply -f k8s/hpa.yaml
```

What to watch in terminal A: the pod starts as **Pending** (no node fits it yet). Auto Mode launches an EC2 node (a new `i-…` row appears), and the pod goes **Running** after about 50 s.

## 4. Open the UI

```bash
kubectl get svc florence   # EXTERNAL-IP is your app URL; a new load balancer's DNS takes ~2-3 min
```

Open `http://<EXTERNAL-IP>` and caption any image. The **Inference metrics** box shows which **pod** answered, which matters in the next step.

## 5. Start the scale test

Use three terminals:

```bash
# Terminal A (from step 3): pods and nodes
# Terminal C: HPA decisions (CPU% vs the 50% target, replica count)
kubectl get hpa florence -w
```

```bash
# Terminal B: start the load, then follow its log (requests per pod)
sed "s|IMAGE_URI|$IMAGE|" k8s/loadtest.yaml | kubectl apply -f -
kubectl logs -f -l job-name=loadtest --max-log-requests 5
```

What you'll see (from a real run):

| Time | HPA | Pods | Nodes |
|---|---|---|---|
| 0:00 | 1% CPU | 1 | 1 |
| 0:40 | 100% CPU, so scale up | 1 → 2 (one **Pending**) | 1 → 2 |
| 2:30 | still hot | 2 → 4 | 2 → 3 |
| 4:00 | still hot | 4 → 6 (max) | 3 → 4 |

Pending pods are the trigger for node scaling: Auto Mode sees pods that don't fit and launches a right-sized EC2 instance in about 30 s. The load-test log shows requests spreading across more and more pod names. While it's under load, submit in the UI again; you may land on a different pod.

### Seeing the scaling data

| Where | What to show |
|---|---|
| `kubectl describe hpa florence` | Event log: *"New size: 4; reason: cpu resource utilization above target"* |
| `kubectl top pods` | CPU and memory per pod |
| EKS console → cluster → **Compute** | Nodes appearing and disappearing |
| EKS console → cluster → **Resources** → Pods | Replica count |
| EC2 console → **Instances** | Auto Mode instances launching and terminating |

## 6. Scale down

```bash
kubectl delete job loadtest
```

Keep terminals A and C visible. Pods drop 6 → 1 after about 2 min (CPU falls below target, then a 60 s stabilization window), and empty nodes are removed about 4 min later. `kubectl describe hpa florence` now shows *"below target"* events.

## 7. Close the cluster (don't skip)

```bash
kubectl delete -f k8s/ -f k8s/gpu/ --ignore-not-found     # removes the load balancer first
aws cloudformation delete-stack --stack-name $CLUSTER
aws cloudformation wait stack-delete-complete --stack-name $CLUSTER   # ~10-15 min
aws ecr delete-repository --repository-name florence --force
```

To show progress, open CloudFormation console → `florence-demo` → **Events**.

If the stack ends in `DELETE_FAILED` on the VPC, something outside the stack (often org automation) left security groups in it. Delete those SGs, then run `delete-stack` again.

## Optional: GPU

Needs G-instance quota in your account.

```bash
docker buildx build --platform linux/amd64 --build-arg TORCH_INDEX=https://download.pytorch.org/whl/cu128 \
  -t ${IMAGE%:*}:gpu --push .
kubectl apply -f k8s/gpu/nodepool.yaml
sed "s|IMAGE_URI|${IMAGE%:*}:gpu|" k8s/gpu/app-gpu.yaml | kubectl apply -f -
```

The metrics box should now say `Device: cuda`.

## Notes

- **Why not Gradio's `share=True` link?** It tunnels to a single pod. With several replicas, each pod gets its own link, so nothing balances across them. The NLB gives one URL for all pods. For a quick single-container demo, `docker run -e GRADIO_SHARE=true ...` still works.
- **Sticky sessions:** Gradio's UI keeps per-session state, so the NLB pins each client IP to one pod. The load test calls the Service from inside the cluster, which spreads requests evenly.
- **One request at a time per pod:** `app.py` wraps inference in a lock. Without it, a burst of parallel requests ran out of memory and got the pod OOMKilled. The lesson: scale out with more pods (HPA), not more threads in one pod.
- **Why bake weights into the image?** At scale-out time, downloading the model from Hugging Face would make every new pod slow to start.
