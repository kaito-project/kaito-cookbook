# ✨ KAITO Cookbook

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

Welcome to the KAITO Cookbook! This repository contains guides, examples, and best practices for working with [KAITO](https://github.com/kaito-project/kaito), the Kubernetes AI Toolchain Operator. Whether you're just getting started or looking to optimize your AI workloads on Kubernetes, you'll find useful recipes here.

## Table of Contents
- [Getting Started](#getting-started)
- [Examples](#examples)
- [Code of Conduct](#code-of-conduct)
- [Contact](#contact)

## Getting Started

To get started with KAITO, follow the [official documentation](https://kaito-project.github.io/kaito/docs/). You'll need:

- Kubernetes cluster (v1.24+)
- Kubectl installed
- KAITO operator installed

## Examples

Explore our collection of examples to see KAITO in action:

### [AKS DCGM & FinOps Observability](./examples/aks-dcgm-finops-observability)
End-to-end GPU observability and FinOps recipe using NVIDIA DCGM Exporter, Azure Managed Prometheus, Grafana dashboards, SRE/FinOps alert rules, and KEDA scale-to-zero for KAITO workloads on AKS

### [Continue.dev](./examples/continue.dev)
Guide on integrating Continue.dev with KAITO

### [LiteLLM](./examples/litellm)
Examples using LiteLLM to manage and deploy multiple large language models

### [PR Agent](./examples/pr-agent)
Pull request agent using KAITO for code review automation

### [RAG Engine with llm-d](./examples/ragengine-llm-d)
Retrieval-Augmented Generation engine built with KAITO and llm-d

### [VS Code Copilot](./examples/vscode-copilot)
Guide on using custom models created by KAITO in VS Code Copilot

## Code of Conduct

KAITO has adopted the [Cloud Native Compute Foundation Code of Conduct](https://github.com/cncf/foundation/blob/main/code-of-conduct.md). For more information see the [KAITO Code of Conduct](CODE_OF_CONDUCT.md).

## Contact

For questions or feedback about KAITO Cookbook:

- [Open an Issue](https://github.com/kaito-project/kaito-cookbook/issues)
- Join our [Discussions](https://github.com/kaito-project/kaito/discussions)
- Email: kaito-dev@microsoft.com
