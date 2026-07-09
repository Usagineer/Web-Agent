# Homelab Network & Infrastructure Diagram

> Transcribed from the Miro board: <https://miro.com/app/board/uXjVJIp6w8o=/>
>
> A security-research / detection-engineering homelab built on pfSense (Netgate)
> segmentation, UniFi switching, a Raspberry Pi Kubernetes cluster, and a fleet of
> Proxmox mini-PC hosts. Application services are published under the `*.kit.int`
> domain behind an NGINX ingress.

---

## 1. VLAN Plan

Routing/firewall is handled by the **Netgate SG-1100** (`10.0.1.1`, DNS `10.0.30.100`).

| VLAN | Purpose         | Subnet      |
|-----:|-----------------|-------------|
| 10   | Management      | `10.0.10.0` |
| 20   | Servers / DevOps| `10.0.20.0` |
| 30   | Kubernetes      | `10.0.30.0` |
| 40   | Cloud Services  | `10.0.40.0` |
| 50   | Security Tools  | `10.0.50.0` |
| 60   | AI Compute      | `10.0.60.0` |
| 70   | User            | `10.0.70.0` |
| 80   | Storage         | `10.0.80.0` |
| 99   | Compromised     | `10.0.99.0` |

---

## 2. Client / Access Layer

**Laptop — Windows & Kali (VLAN 70)**

- Wireshark
- Burp Suite
- Ghidra
- Nmap
- Office Tools (Chrome, PDF, PowerPoint, Word, Excel, Chat, AI, Twingate, Password manager)

---

## 3. Network / Edge

| Device                 | Address                 | Notes                                              |
|------------------------|-------------------------|----------------------------------------------------|
| GL-AXT 1800 (travel router) | `192.168.8.1`      | Upstream edge router                               |
| Netgate SG-1100 (pfSense)   | `10.0.1.1`         | Core router/firewall; DNS `10.0.30.100`; VLANs + firewall rules |
| UniFi Network Pi       | `10.0.1.2:8443`         | UniFi controller — `https://connect.raspberrypi.com/sign-in` |
| Ubiquiti UniFi Lite 16-Port Gigabit PoE+ (×2) | —      | Access switching                                   |

---

## 4. Out-of-Band Management (KVM)

| Device      | Address      | Notes                                   |
|-------------|--------------|-----------------------------------------|
| JetKVM      | `10.0.1.30`  | Paired with EZCOO KVM (host group A)    |
| EZCOO KVM   | `10.0.1.30`  | Port mirroring                          |
| JetKVM      | `10.0.1.31`  | Paired with EZCOO KVM (host group B)    |
| JetKVM      | `10.0.1.32`  | Fronts the Kubernetes cluster via EZCOO KVM |

---

## 5. Kubernetes Cluster (VLAN 30)

Proxmox management at `10.0.1.17:8006`. Raspberry Pi–based cluster, reached
out-of-band through EZCOO KVM → JetKVM `10.0.1.32`.

| Node          | Role          | Address        |
|---------------|---------------|----------------|
| Pi1-k8s-cp1   | Control plane | `10.0.30.11`   |
| Pi2-k8s-w1    | Worker        | `10.0.30.21`   |
| Pi3-k8s-w2    | Worker        | `10.0.30.22`   |
| Pi4-k8s-w3    | Worker        | `10.0.30.23`   |

---

## 6. Proxmox Hosts (Physical Compute)

| Host             | VLAN / Role            | VLAN Gateway | Proxmox Mgmt      | CPU                    | RAM   | Storage |
|------------------|------------------------|--------------|-------------------|------------------------|-------|---------|
| Geekom AS 6      | 10 — Management        | `10.0.10.1`  | `10.0.1.13:8006`  | 8 Cores                | 32 GB | 1 TB    |
| Minisforum MS-A2 | 50 — Security Tools    | `10.0.50.1`  | `10.0.1.14:8006`  | 16 Cores               | 96 GB | 3 TB    |
| Minisforum MS-A2 | 20 — DevOps            | `10.0.20.1`  | `10.0.1.15:8006`  | 6 P-cores / 8 E-cores  | 96 GB | 3 TB    |
| Minisforum MS-01 | 99 — Compromised       | `10.0.99.1`  | `10.0.1.16:8006`  | 16 Cores               | 96 GB | 3 TB    |
| Minisforum MS-A2 | 40 — Cloud Services    | `10.0.40.1`  | `10.0.1.18:8006`  | 16 Cores               | 96 GB | 3 TB    |
| Minisforum MS-A2 | 80 — Storage           | `10.0.80.1`  | `10.0.1.19:8006`  | 16 Cores               | 96 GB | 3 TB    |
| Local LLM Server | 60 — AI Compute        | —            | —                 | Mini PC (`192.168.99.10`) + eGPU (RTX 4090) | — | — |

---

## 7. Virtual Machines by VLAN

### VLAN 10 — Management (Geekom AS 6)

| VM               | vCPU   | Storage | RAM   | Address       |
|------------------|--------|---------|-------|---------------|
| PDM              | 2 Core | SSD     | 4 GB  | `10.0.10.2`   |
| PiHole DNS       | 2 Core | 128 GB  | 4 GB  | `10.0.10.3`   |
| Caddy reverse proxy | 2 Core | 32 GB | 4 GB  | `10.0.10.4`   |
| Management Tools | 4 Core | 128 GB  | 8 GB  | `10.0.10.4`   |
| Monitoring VM    | 4 Core | 256 GB  | 8 GB  | `10.0.10.5`   |

Supporting tooling: **Ansible / Terraform CLI**, **Loki**, **Prometheus**, **Grafana**.

### VLAN 50 — Security Tools (Minisforum MS-A2)

| VM                      | vCPU   | Storage | RAM    | Address       |
|-------------------------|--------|---------|--------|---------------|
| Security Onion VM       | 8 Core | 600 GB  | 16 GB  | `10.0.50.2`   |
| Tenable                 | 4 Core | 256 GB  | 8 GB   | `10.0.50.30`  |
| MISP VM                 | 4 Core | SSD     | 4 GB   | `10.0.50.50`  |
| SIFT Workstation / Cuckoo | 4 Core | 256 GB | 8 GB  | `10.0.50.40`  |
| Covenant C2             | 3 Core | 256 GB  | 4 GB   | `10.0.50.60`  |

### VLAN 20 — DevOps (Minisforum MS-A2)

| VM            | vCPU   | Storage | RAM    | Address       |
|---------------|--------|---------|--------|---------------|
| GitLab        | 8 Core | SSD     | 16 GB  | `10.0.20.2`   |
| GitLab Runner | 3 Core | 256 GB  | 8 GB   | `10.0.20.3`   |
| Atlantis      | 3 Core | 256 GB  | 8 GB   | `10.0.20.20`  |
| Vault         | 3 Core | 256 GB  | 8 GB   | `10.0.20.30`  |

### VLAN 99 — Compromised (Minisforum MS-01)

Isolated lab range — **Compromise VM**:

| VM   | vCPU   | Storage | RAM    | Address       |
|------|--------|---------|--------|---------------|
| DC   | 2 Core | 256 GB  | 16 GB  | `10.0.99.2`   |
| Host | 2 Core | 256 GB  | 16 GB  | `10.0.99.3`   |
| DVWA | —      | —       | —      | —             |

### VLAN 60 — AI Compute

- **Local LLM Server** — Mini PC (`192.168.99.10`) with eGPU (RTX 4090).

---

## 8. KIT Services Stack (VLAN 40 — Cloud Services)

Application platform published under `*.kit.int`, fronted by **NGINX Ingress** and
backed by **PostgreSQL**.

### Core Platform / SSO

| Service     | Hostname               |
|-------------|------------------------|
| Keycloak    | `keycloak.kit.int`     |
| RocketChat  | `rocketchat.kit.int`   |
| MongoDB     | —                      |
| n8n         | `n8n.kit.int`          |

> Keycloak provides **SSO** across the stack.

### Hunt

- MITRE ATT&CK
- MISP

### Security Onion

- Security Onion
- Custom SO API

### Enrichment

- VirusTotal (VT)
- AI
- Database
- Malware Bazaar

### Apps / Utilities

| Service                | Hostname            |
|------------------------|---------------------|
| draw.io                | `drawio.kit.int`    |
| Obsidian               | `obsidian.kit.int`  |
| Homepage               | `homepage.kit.int`  |
| MITRE ATT&CK Navigator | `homepage.kit.int`  |
| LocalStack             | `homepage.kit.int`  |

---

## 9. Topology Overview

```mermaid
graph TD
    subgraph CLIENT["Client / Access — VLAN 70"]
        LAPTOP["Laptop (Windows & Kali)<br/>Wireshark · Burp · Ghidra · Nmap · Office Tools"]
    end

    subgraph EDGE["Network / Edge"]
        GLAXT["GL-AXT 1800<br/>192.168.8.1"]
        NETGATE["Netgate SG-1100 (pfSense)<br/>10.0.1.1 · DNS 10.0.30.100"]
        UNIFIPI["UniFi Network Pi<br/>10.0.1.2:8443"]
        SW1["UniFi Lite 16-Port PoE+ #1"]
        SW2["UniFi Lite 16-Port PoE+ #2"]
    end

    subgraph OOB["Out-of-Band Mgmt"]
        JET30["JetKVM 10.0.1.30"]
        JET31["JetKVM 10.0.1.31"]
        JET32["JetKVM 10.0.1.32"]
        EZCOO["EZCOO KVM (Port Mirroring)"]
    end

    subgraph K8S["Kubernetes Cluster — VLAN 30 (10.0.1.17:8006)"]
        CP1["Pi1-k8s-cp1<br/>10.0.30.11"]
        W1["Pi2-k8s-w1<br/>10.0.30.21"]
        W2["Pi3-k8s-w2<br/>10.0.30.22"]
        W3["Pi4-k8s-w3<br/>10.0.30.23"]
    end

    subgraph HOSTS["Proxmox Hosts"]
        GEEKOM["Geekom AS 6 — VLAN 10<br/>10.0.1.13:8006"]
        MSA2_50["Minisforum MS-A2 — VLAN 50<br/>10.0.1.14:8006"]
        MSA2_20["Minisforum MS-A2 — VLAN 20<br/>10.0.1.15:8006"]
        MS01_99["Minisforum MS-01 — VLAN 99<br/>10.0.1.16:8006"]
        MSA2_40["Minisforum MS-A2 — VLAN 40<br/>10.0.1.18:8006"]
        MSA2_80["Minisforum MS-A2 — VLAN 80<br/>10.0.1.19:8006"]
        LLM["Local LLM Server — VLAN 60<br/>Mini PC + eGPU 4090"]
    end

    KIT["KIT Services Stack — *.kit.int<br/>NGINX Ingress · Keycloak SSO · PostgreSQL<br/>Hunt · Security Onion · Enrichment · Apps"]

    LAPTOP --> GLAXT --> NETGATE
    NETGATE --> UNIFIPI
    NETGATE --> SW1
    NETGATE --> SW2

    SW1 --> GEEKOM
    SW1 --> MSA2_50
    SW1 --> MSA2_20
    SW2 --> MS01_99
    SW2 --> MSA2_40
    SW2 --> MSA2_80
    SW2 --> LLM
    SW1 --> K8S

    EZCOO --- JET30
    EZCOO --- JET31
    EZCOO --- JET32
    JET32 --- K8S

    MSA2_40 --> KIT
    K8S -.-> KIT
```

---

### Notes / Assumptions

- Storage figures for **PDM**, **MISP VM**, and **GitLab** show "SSD" over the size
  field on the board (value obscured); recorded here as `SSD`.
- **Management Tools** and **Caddy** both show `10.0.10.4` on the board — likely a
  duplicate to reconcile.
- Several KIT apps (Homepage, ATT&CK Navigator, LocalStack) share the
  `homepage.kit.int` hostname as drawn.
- Switch-to-host and KVM wiring is inferred from the board layout; exact port
  assignments are not labeled on the diagram.
