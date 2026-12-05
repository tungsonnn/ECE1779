## Session Title: Determining HTTPS Enforcement Method with DO Load Balancer

Context: Asked how to implement HTTPS on a DO Load Balancer
 
### Prompt
 
enforcing HTTPS with DOKS load balancer
 
### AI Response
 
There are two common ways to do it on DOKS, depending on where you want TLS to terminate.

Option 1: Terminate TLS at the load balancer

Use annotations on a Service of type LoadBalancer. First get a certificate ID, either by uploading a cert or by creating a Let's Encrypt cert in the DO control panel (the domain's DNS must be on DigitalOcean for that): 
(Claude provided code)
The LB decrypts on 443 and forwards plain HTTP to your pods. The redirect annotation makes the LB answer port 80 with a 301 to HTTPS.

If you already use the cert ID annotation, you can also use do-loadbalancer-tls-passthrough: "true" instead to terminate TLS in your pods. In that case the LB can't inspect traffic, and you'd handle the certificate yourself.

Option 2: Ingress controller plus cert-manager

This is the more common setup if you have multiple apps or want automatic cert renewal without DO-managed DNS:

Install ingress-nginx. It creates the DO load balancer for you.
Install cert-manager and create a ClusterIssuer for Let's Encrypt.
Add TLS to your Ingress:
(Claude provided code)

 
### What Your Team Did With It

1. The useful information from this interaction was Option 1, which showed how TLS could be terminated at the load balancer using our Cloudflare certificates
2. Option 2 was not applicable as we did not use nginx in our architecture design
3. The suggestion failed to mention the load balancer type had to be set to REGIONAL, as the load balancer we originally created was a `REGIONAL_NETWORK` type and could terminate TLS, thus it silently ignored our Cloudflare certificates and HTTPS configuration

## Session Title: Asking for precedent before adopting a design

Context: the AI had proposed a "two-phase" audit log (insert a pending row before calling the LLM, update it afterward, refuse the request if the first write fails). Before accepting it, we asked whether this was real practice.

### Prompt

Is there any precedent online, or in other principles, that this would be the standard?

### AI Response

There's solid precedent for the principles behind it, but it isn't universal practice. That distinction is worth understanding, and worth stating in your proposal.

**Where the precedent is strong**

1. **Fail-safe defaults (Saltzer & Schroeder, 1975).** This is one of the classic security design principles. It was formalized by Saltzer and Schroeder in 1975 as one of eight design principles for information protection, originally meaning access decisions should be based on permission rather than exclusion. The general idea is that when something unexpected happens, the system should fall into a known-safe state rather than an open, permissive, or undefined one. "Database down, so refuse the request" applies this directly.

2. **NIST SP 800-53, control AU-5.** This is the U.S. federal security standard, and it has a control specifically about what to do when audit logging fails. The base control requires organizations to alert defined personnel within a set time period when audit logging fails, and take additional organization-defined actions. Its enhancement AU-5(4), "Shutdown on Failure", lets a system invoke a full shutdown, partial shutdown, or degraded operational mode with limited functionality when defined audit failures occur. Your 503-on-audit-failure is a "partial shutdown" in exactly this sense. AU-5 also justifies Team member 3's alert: notify someone when logging breaks.

3. **Write-ahead logging.** PostgreSQL itself works this way: it records what it's about to do in a log before doing it, so a crash always leaves a trace. Your "insert `pending` before the LLM call" is the same idea applied to your request flow.

**Where it's not the standard**

- **Popular LLM gateways log asynchronously.** LiteLLM, probably the most widely used open-source LLM proxy, writes its request logs to the database in batches. Its production guide recommends writing spend updates every 60 seconds instead of on every request, because per-request writes become a database hot spot at production traffic. So under heavy load, the industry often prefers best-effort logging over blocking requests.
- **Even strict frameworks don't always require shutdown.** FedRAMP, the U.S. government's cloud security program, fills in AU-5's "additional actions" with overwrite oldest record rather than shutdown. Fail-closed is one option among several, chosen based on what matters most.

**What this means for you**

Your design isn't "the standard way." It's a **deliberate choice at the high-assurance end of an established spectrum**, and your constraints justify it: traffic is low, so per-request writes cost nothing, and the project's whole purpose is privacy guarantees. That makes a strong proposal argument, for example:

> We write a pending audit record before any data leaves the system and fail closed if it cannot be written, applying the fail-safe defaults principle (Saltzer & Schroeder) and NIST SP 800-53 AU-5(4). Production gateways such as LiteLLM batch their logs for throughput; at our expected traffic, per-request writes are inexpensive, so we choose the stronger guarantee.

This is exactly the "tradeoffs and alternatives" reasoning the 50% section rewards, and it gives you a ready answer if Q&A asks "why not log asynchronously?"

Are you happy to lock in Decision 1 with the two-phase, fail-closed audit? If so, we'll move to **Decision 2: how Presidio runs**.

### What Our Team Did With It

- We didn't adopt the AI's proposal on its word. Asking for precedent surfaced counter-evidence (production gateways like LiteLLM log asynchronously), which reframed the design as a tradeoff between privacy guarantees and availability rather than a best practice.
- We declined to lock it in when the AI asked. We kept the simpler single-write design as the plan, wrote up the two-phase version for the team, and the team adopted it after weighing the tradeoff at our low traffic.
- We dropped the NIST citation from our proposal because we couldn't explain the standard confidently in Q&A, keeping only the fail-safe principle and the LiteLLM counterexample.


## 2. Questioning whether replicas were actually required

Context: the AI had been assuming three proxy replicas and had told us the course requires replication. We asked why we needed three, then whether replicas were required at all.

### Prompt

Why do we need a replica? Is it a requirement in the assignment?

### AI Response

Not explicitly, for Kubernetes. I overstated it earlier. Here's what the handout actually says:

- **For the Kubernetes option,** the required pieces are Deployments, Services, and PersistentVolumeClaims. Replicas aren't listed.
- **For the Docker Swarm option,** service replication and load balancing *are* explicitly required.
- **For the presentation,** you must demonstrate orchestration, and the handout gives replication and load balancing as the examples of what that means.

So with Kubernetes, one replica wouldn't technically break a rule. But it would weaken your grade in practice:

- **Your orchestration demo would have little to show.** With one copy, Kubernetes is just restarting a single container, which Docker Compose can also do. Replicas plus load balancing are what make orchestration visible: kill a pod, and traffic keeps flowing.
- **The 35% "Cloud Architecture" criterion** looks at whether you implemented orchestration coherently. 2 replicas is the simplest evidence.
- **It costs almost nothing.** It's one number in your Deployment manifest (`replicas: 2`), and the proxy is light, around 100 MB per copy.
- **It's part of your own design story.** Your Motivation describes an always-available gateway that every tenant depends on.

The only real cost is the one we just found: per-pod state like rate-limit counters has to be shared. That's a good problem to have, because solving it shows systems thinking in the proposal.

My recommendation stays at 2 replicas, but it's a design choice, not a course rule. Do you want to keep 2?

### What Our Team Did With It

- We caught an overstated requirement: replication is required for the Swarm option, not Kubernetes. We recorded replicas as our own design choice rather than a course rule.
- We reduced the plan from 3 to 2 proxy replicas, matching a two-node cluster.
- Thinking about multiple replicas exposed a hidden problem: rate-limit counters kept in each pod's memory would give a tenant a separate limit per replica. We moved rate limits into PostgreSQL so they are shared.