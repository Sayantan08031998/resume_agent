"""Comprehensive skills taxonomy for resume matching.

Every entry maps a canonical skill to its aliases/variants so that
"ReactJS", "react.js" and "React" all resolve to the same skill.
`category` powers explainable scoring output.
"""
from __future__ import annotations

# canonical skill -> (aliases, category)
TAXONOMY: dict[str, tuple[list[str], str]] = {
    # ---------------------------------------------------------- languages
    "python": (["python3", "py"], "Language"),
    "java": (["java 8", "java 11", "java 17", "core java"], "Language"),
    "javascript": (["js", "es6", "ecmascript", "vanilla js"], "Language"),
    "typescript": (["ts"], "Language"),
    "c": (["c language"], "Language"),
    "c++": (["cpp", "c plus plus"], "Language"),
    "c#": (["csharp", "cs"], "Language"),
    "go": (["golang"], "Language"),
    "rust": (["rustlang"], "Language"),
    "ruby": (["ruby on rails", "rails"], "Language"),
    "php": ([], "Language"),
    "swift": ([], "Language"),
    "kotlin": ([], "Language"),
    "scala": ([], "Language"),
    "r": (["r language", "rstudio"], "Language"),
    "matlab": ([], "Language"),
    "dart": ([], "Language"),
    "perl": ([], "Language"),
    "haskell": ([], "Language"),
    "elixir": ([], "Language"),
    "lua": ([], "Language"),
    "bash": (["shell", "shell scripting", "zsh", "unix shell"], "Language"),
    "sql": (["ansi sql", "t-sql", "pl/sql", "plsql", "mysql", "postgres", "postgresql", "psql", "sqlite", "sql server", "mssql"], "Language"),
    "html": (["html5", "xhtml"], "Language"),
    "css": (["css3", "scss", "sass", "less", "styled-components"], "Language"),
    "vba": ([], "Language"),
    "objective-c": (["objective c"], "Language"),

    # ------------------------------------------------------------ frontend
    "react": (["reactjs", "react.js", "react js"], "Frontend"),
    "angular": (["angularjs", "angular.js", "angular 2+"], "Frontend"),
    "vue": (["vuejs", "vue.js", "nuxt"], "Frontend"),
    "svelte": (["sveltekit"], "Frontend"),
    "next.js": (["nextjs", "next js"], "Frontend"),
    "redux": (["redux toolkit", "mobx"], "Frontend"),
    "tailwind css": (["tailwind", "tailwindcss"], "Frontend"),
    "bootstrap": (["bootstrap 4", "bootstrap 5"], "Frontend"),
    "jquery": ([], "Frontend"),
    "webpack": (["vite", "rollup", "esbuild", "parcel"], "Frontend"),
    "graphql": (["apollo", "apollo client", "relay"], "Frontend"),
    "web accessibility": (["a11y", "wcag", "accessibility"], "Frontend"),
    "responsive design": (["mobile-first", "responsive"], "Frontend"),
    "figma": (["sketch", "adobe xd"], "Design"),
    "ux/ui design": (["ui design", "ux design", "user experience", "user interface", "product design"], "Design"),

    # ------------------------------------------------------------- backend
    "node.js": (["node", "nodejs", "node js"], "Backend"),
    "express": (["expressjs", "express.js", "nestjs", "koa"], "Backend"),
    "django": ([], "Backend"),
    "flask": ([], "Backend"),
    "fastapi": (["fast api"], "Backend"),
    "spring boot": (["spring", "spring framework", "springboot"], "Backend"),
    ".net": (["dotnet", "asp.net", "asp.net core", "entity framework"], "Backend"),
    "laravel": ([], "Backend"),
    "rails": ([], "Backend"),
    "rest api": (["rest", "restful", "restful api", "rest apis", "api development", "webservices", "web services"], "Backend"),
    "grpc": (["protocol buffers", "protobuf"], "Backend"),
    "microservices": (["microservice architecture", "service oriented architecture", "soa"], "Architecture"),
    "system design": (["systems design", "distributed systems", "scalability", "high availability", "hld", "lld"], "Architecture"),
    "message queues": (["kafka", "rabbitmq", "activemq", "sqs", "pub/sub", "redis pub/sub", "event streaming"], "Architecture"),
    "websockets": (["websocket", "socket.io", "real-time"], "Backend"),

    # --------------------------------------------------------------- cloud
    "aws": (["amazon web services", "ec2", "s3", "lambda", "dynamodb", "cloudformation", "eks", "ecs"], "Cloud"),
    "azure": (["microsoft azure", "aks", "azure functions"], "Cloud"),
    "gcp": (["google cloud", "google cloud platform", "bigquery", "cloud run"], "Cloud"),
    "docker": (["containers", "containerization", "containerisation", "podman"], "DevOps"),
    "kubernetes": (["k8s", "helm", "kubectl"], "DevOps"),
    "terraform": (["iac", "infrastructure as code", "pulumi", "cloudformation"], "DevOps"),
    "ansible": (["chef", "puppet"], "DevOps"),
    "ci/cd": (["ci cd", "cicd", "continuous integration", "continuous delivery", "continuous deployment", "jenkins", "github actions", "gitlab ci", "circleci", "travis ci", "azure pipelines", "bamboo", "teamcity"], "DevOps"),
    "monitoring": (["prometheus", "grafana", "datadog", "new relic", "elk stack", "elasticsearch", "splunk", "observability", "opentelemetry", "zipkin", "jaeger"], "DevOps"),
    "linux": (["unix", "ubuntu", "centos", "rhel", "debian", "fedora"], "DevOps"),
    "nginx": (["apache http server", "httpd", "apache", "load balancer", "haproxy", "envoy"], "DevOps"),
    "serverless": (["faas", "lambda functions", "azure functions", "google cloud functions"], "Cloud"),

    # ------------------------------------------------------------------ db
    "mongodb": (["mongo", "nosql", "documentdb"], "Database"),
    "redis": (["memcached", "elasticache", "in-memory cache"], "Database"),
    "cassandra": (["scylla", "dynamodb", "hbase"], "Database"),
    "elasticsearch": (["opensearch", "solr", "lucene"], "Database"),
    "neo4j": (["graph database", "arangodb", "janusgraph"], "Database"),
    "oracle": (["oracle db", "oracle database", "pl/sql"], "Database"),
    "data modeling": (["database design", "schema design", "er diagram", "normalization"], "Database"),
    "snowflake": (["redshift", "bigquery", "synapse", "databricks sql"], "Data Warehouse"),
    "etl": (["elt", "data pipelines", "data pipeline", "airflow", "informatica", "talend", "ssis", "dbt"], "Data Engineering"),

    # ------------------------------------------------------------- data/ml
    "machine learning": (["ml", "supervised learning", "unsupervised learning", "scikit-learn", "sklearn", "xgboost", "lightgbm", "random forest", "svm", "regression analysis", "logistic regression", "regression model", "classification model", "clustering"], "AI/ML"),
    "deep learning": (["neural networks", "cnn", "rnn", "lstm", "transformers", "tensorflow", "keras", "jax", "onnx"], "AI/ML"),
    "nlp": (["natural language processing", "text mining", "spacy", "nltk", "huggingface", "hugging face", "llm", "llms", "large language models", "bert", "gpt", "prompt engineering", "rag", "embeddings", "vector database", "langchain", "genai", "generative ai"], "AI/ML"),
    "computer vision": (["opencv", "image processing", "object detection", "segmentation", "yolo"], "AI/ML"),
    "data analysis": (["data analytics", "analytics", "exploratory data analysis", "eda", "statistical analysis", "statistics", "hypothesis testing", "a/b testing", "ab testing", "experimentation", "pandas", "numpy", "matplotlib", "seaborn", "plotly", "tableau", "power bi", "looker", "excel", "dashboards"], "Data"),
    "mlops": (["mlflow", "kubeflow", "model deployment", "feature store", "sagemaker", "vertex ai", "model monitoring", "weights & biases", "wandb"], "AI/ML"),
    "spark": (["pyspark", "apache spark", "hadoop", "hive", "mapreduce", "flink", "kafka streams"], "Data Engineering"),
    "data engineering": (["data warehousing", "lakehouse", "delta lake", "apache iceberg", "medallion architecture", "streaming", "batch processing"], "Data Engineering"),

    # ------------------------------------------------------------ testing
    "testing": (["unit testing", "test driven development", "tdd", "bdd", "integration testing", "e2e testing", "end-to-end testing", "qa", "quality assurance", "manual testing", "automation testing", "test automation", "pytest", "unittest", "jest", "mocha", "chai", "junit", "testng", "cypress", "playwright", "selenium", "appium", "postman", "soapui", "load testing", "performance testing", "jmeter", "gatling", "k6", "stress testing", "regression testing", "smoke testing", "test cases", "bug tracking", "jira", "coverage", "code coverage", "mocking", "contract testing", "pact"], "Testing"),

    # --------------------------------------------------------------- tools
    "git": (["version control", "github", "gitlab", "bitbucket", "git commit", "branching", "merge conflicts", "pull request", "pr review"], "Tools"),
    "vs code": (["vscode", "visual studio code", "intellij", "pycharm", "eclipse", "netbeans", "visual studio"], "Tools"),
    "jupyter": (["jupyter notebook", "colab", "jupyterlab", "zeppelin"], "Tools"),
    "postman": (["insomnia", "swagger", "openapi", "api testing", "curl"], "Tools"),
    "agile": (["scrum", "kanban", "sprint planning", "agile methodologies", "safe", "waterfall", "standups", "retrospectives", "backlog grooming", "user stories", "jira", "confluence", "trello", "asana", "notion"], "Process"),
    "devops": (["dev ops", "sre", "site reliability", "platform engineering", "release management", "deployment", "blue-green deployment", "canary releases", "rollback strategies"], "Process"),
    "security": (["cybersecurity", "cyber security", "infosec", "information security", "vulnerability assessment", "threat modeling", "encryption", "oauth", "jwt", "authentication", "authorization", "rbac", "zero trust", "compliance", "gdpr", "hipaa", "pci-dss", "iso 27001", "soc 2", "risk assessment", "identity and access management", "iam", "kms", "secret management", "vault"], "Security"),
    "blockchain": (["solidity", "ethereum", "smart contracts", "web3", "hyperledger", "cryptocurrency", "defi"], "Emerging Tech"),
    "iot": (["internet of things", "mqtt", "embedded systems", "raspberry pi", "arduino", "firmware", "rtos"], "Emerging Tech"),
    "ar/vr": (["augmented reality", "virtual reality", "unity", "unreal engine", "metaverse", "xr"], "Emerging Tech"),
    "robotics": (["ros", "ros2", "autonomous systems", "slam", "control systems", "plc", "scada"], "Emerging Tech"),
    "quantum computing": (["qiskit", "quantum algorithms", "qubits"], "Emerging Tech"),

    # ------------------------------------------- foundation-model roles
    # Skills for the research, ML, kernel, HPC, data, security and
    # partnerships openings. Role rubrics live in roles.yaml.
    "pytorch": (["torch", "pytorch lightning", "libtorch"], "AI/ML"),
    "megatron-lm": (["megatron", "megatron lm", "megatron-core", "megatron core", "nemo megatron"], "AI/ML"),
    "distributed training": (["deepspeed", "fsdp", "pytorch distributed", "torch.distributed", "ddp",
                              "data parallelism", "tensor parallelism", "pipeline parallelism",
                              "expert parallelism", "model parallelism", "zero optimizer", "zero-3",
                              "multi-node training", "nccl", "horovod", "torchtitan"], "AI/ML"),
    "llm pretraining": (["pretraining", "pre-training", "continued pretraining", "foundation model training",
                         "scaling laws", "language model pretraining", "training from scratch"], "AI/ML"),
    "llm post-training": (["post-training", "sft", "supervised fine-tuning", "rlhf", "dpo", "ppo", "grpo",
                           "preference optimization", "preference optimisation", "reward modeling",
                           "reward modelling", "instruction tuning", "trl", "verl", "nemo-rl",
                           "openrlhf"], "AI/ML"),
    "training optimization": (["mixed precision", "mixed-precision", "bf16", "fp16 training",
                               "activation checkpointing", "gradient checkpointing",
                               "gradient accumulation", "memory-efficient training"], "AI/ML"),
    "model architecture research": (["mixture of experts", "moe", "mamba", "state space models",
                                     "attention mechanisms", "diffusion models", "transformer architectures",
                                     "efficient architectures"], "AI/ML"),
    "llm inference": (["vllm", "sglang", "tensorrt-llm", "flashattention", "flash attention", "flash-attention",
                       "paged attention", "pagedattention", "speculative decoding", "kv cache", "kv-cache",
                       "llama.cpp", "inference optimization", "inference optimisation", "model serving"], "AI/ML"),
    "quantization": (["quantisation", "int8", "int4", "fp8", "gptq", "awq", "post-training quantization",
                      "quantization-aware training"], "AI/ML"),
    "llm evaluation": (["llm evals", "evals", "model evaluation", "lm-evaluation-harness", "lm-eval",
                        "benchmark creation", "benchmarking llms", "evaluation harness"], "AI/ML"),
    "llm agents": (["agentic", "ai agents", "agentic ai", "agentic workflows", "tool use", "function calling",
                    "langgraph", "autogen", "crewai", "multi-agent"], "AI/ML"),
    "synthetic data": (["synthetic data generation", "data synthesis", "magpie"], "AI/ML"),
    "research publications": (["neurips", "icml", "iclr", "emnlp", "naacl", "cvpr", "aaai", "arxiv",
                               "first author", "peer-reviewed", "publications"], "Research"),
    "cuda": (["cuda programming", "cuda c", "cuda c++", "cuda kernels", "cuda-gdb", "cupti", "ptx"], "GPU/HPC"),
    "triton": (["openai triton", "triton kernels", "tilelang"], "GPU/HPC"),
    "gpu kernel optimization": (["gpu kernel optimisation", "kernel optimization", "kernel optimisation",
                                 "kernel fusion", "gpu kernels", "tensor cores", "tensor core", "wmma",
                                 "warp specialization", "warp specialisation", "persistent kernels",
                                 "shared memory tuning", "roofline", "roofline analysis",
                                 "gpu performance optimization", "gpu performance optimisation"], "GPU/HPC"),
    "gpu profiling": (["nsight systems", "nsight compute", "nsys", "ncu", "nvprof"], "GPU/HPC"),
    "nvidia gpu libraries": (["cutlass", "cublas", "cudnn", "tensorrt", "thrust"], "GPU/HPC"),
    "hpc": (["high performance computing", "high-performance computing", "supercomputing", "supercomputer",
             "hpc cluster", "hpc clusters"], "GPU/HPC"),
    "slurm": (["slurm workload manager", "sbatch", "srun", "slurmctld", "pbs pro"], "GPU/HPC"),
    "gpu cluster management": (["gpu cluster", "gpu clusters", "nvidia-smi", "dcgm", "cmsh",
                                "bright cluster manager", "base command manager", "nvidia dgx", "dgx"], "GPU/HPC"),
    "infiniband": (["ibstat", "rdma", "roce", "mellanox", "ucx"], "GPU/HPC"),
    "parallel file systems": (["weka", "lustre", "gpfs", "spectrum scale", "beegfs", "vast data",
                               "distributed storage"], "GPU/HPC"),
    "hpc containers": (["enroot", "pyxis", "singularity", "apptainer"], "GPU/HPC"),
    "mpi": (["openmpi", "open mpi", "mpich", "mpi4py"], "GPU/HPC"),
    "data curation": (["dataset curation", "corpus development", "corpus curation", "data quality",
                       "data cleaning", "data filtering", "heuristic filtering", "quality filtering",
                       "dataset quality", "training data curation", "corpus diversity"], "Data"),
    "annotation": (["data annotation", "data labeling", "data labelling", "annotation guidelines",
                    "human-in-the-loop", "inter-annotator agreement", "annotator consistency",
                    "label studio", "preference data", "preference datasets"], "Data"),
    "deduplication": (["dedup", "deduplicate", "near-duplicate", "near duplicate", "minhash", "lsh",
                       "semantic deduplication", "contamination detection", "decontamination"], "Data"),
    "dataset tooling": (["hugging face datasets", "huggingface datasets", "apache arrow", "pyarrow",
                         "parquet", "jsonl", "webdataset", "polars", "lakefs", "dvc"], "Data"),
    "distributed data processing": (["dask", "ray data", "ray cluster", "anyscale", "apache beam"], "Data"),
    "web scraping": (["web crawling", "web crawler", "crawler", "scrapy", "beautifulsoup", "beautiful soup",
                      "common crawl", "html parsing"], "Data"),
    "speech processing": (["asr", "tts", "speech recognition", "text-to-speech", "speech-to-text",
                           "common voice", "openslr", "audio datasets", "whisper", "kaldi", "espnet"], "AI/ML"),
    "vector search": (["faiss", "milvus", "pinecone", "weaviate", "qdrant"], "AI/ML"),
    "offensive security": (["penetration testing", "pentesting", "pentest", "penetration tester", "red team",
                            "red teaming", "metasploit", "burp suite", "nmap", "sqlmap", "hashcat",
                            "john the ripper", "impacket", "bloodhound", "cobalt strike",
                            "kali linux", "exploit development", "active directory attacks",
                            "oscp", "osep", "osce", "gpen", "crto"], "Security"),
    "reverse engineering": (["ghidra", "ida pro", "radare2", "binary analysis", "binary exploitation",
                             "pwntools", "pwndbg", "rop chains", "heap exploitation", "shellcode",
                             "malware analysis"], "Security"),
    "vulnerability research": (["sast", "dast", "semgrep", "codeql", "fuzzing", "afl++", "libfuzzer",
                                "syzkaller", "cve", "cves", "bug bounty", "patch diffing",
                                "vulnerability researcher"], "Security"),
    "detection engineering": (["soc analyst", "security operations center", "siem", "incident response", "dfir", "threat hunting", "zeek",
                               "suricata", "wazuh", "velociraptor", "sigma rules", "yara", "osquery",
                               "digital forensics", "memory forensics", "blue team", "wireshark",
                               "gcih"], "Security"),
    "security frameworks": (["mitre att&ck", "mitre attack", "owasp", "owasp top 10", "nist csf", "cvss",
                             "cwe", "ptes", "osstmm"], "Security"),
    "ctf": (["capture the flag", "hackthebox", "hack the box", "tryhackme", "picoctf", "def con ctf",
             "cybench", "cyberseceval"], "Security"),
    "sandboxing": (["gvisor", "firecracker", "nsjail", "seccomp", "qemu", "kvm", "sandbox isolation"], "Security"),
    "solution architecture": (["solutions architect", "solution architect", "solutions architecture",
                               "solution design", "pre-sales", "presales", "technical pre-sales",
                               "solutions engineer", "customer engineer", "enterprise architecture"], "Business"),
    "partnerships": (["strategic partnerships", "partner management", "partnership management", "alliances",
                      "channel partnerships", "joint gtm", "co-development", "business development"], "Business"),
    "go-to-market": (["gtm", "go to market", "gtm strategy"], "Business"),
    "government procurement": (["rfp", "rfps", "eoi", "request for proposal", "tender", "tenders",
                                "gem portal", "public sector", "government clients", "govtech"], "Business"),
    "stakeholder management": (["stakeholder engagement", "enterprise stakeholders", "c-suite",
                                "executive stakeholders"], "Business"),

    # ------------------------------------------------------- soft skills
    "communication": (["written communication", "verbal communication", "presentation skills", "public speaking", "storytelling", "active listening", "documentation", "business writing"], "Soft Skill"),
    "leadership": (["team lead", "team leadership", "people management", "mentoring", "mentorship", "coaching", "delegation", "decision making", "conflict resolution", "performance reviews", "hiring", "1:1s", "one-on-ones", "servant leadership", "change management"], "Soft Skill"),
    "problem solving": (["analytical thinking", "critical thinking", "analytical skills", "troubleshooting", "root cause analysis", "debugging", "first principles thinking", "structured thinking"], "Soft Skill"),
    "teamwork": (["collaboration", "cross-functional", "cross functional teams", "pair programming", "knowledge sharing", "client interaction", "customer service", "team player"], "Soft Skill"),
    "time management": (["prioritization", "prioritisation", "multitasking", "deadline management", "organizational skills", "organisation skills", "planning", "estimation"], "Soft Skill"),
    "adaptability": (["flexibility", "learning agility", "fast learner", "quick learner", "self-starter", "self-motivated", "growth mindset", "resilience", "ownership", "proactive", "initiative", "curiosity"], "Soft Skill"),
    "creativity": (["innovation", "ideation", "brainstorming", "design thinking", "out-of-the-box thinking", "lateral thinking"], "Soft Skill"),
    "negotiation": (["persuasion", "influencing", "stakeholder buy-in", "vendor management", "contract negotiation"], "Soft Skill"),
    "project management": (["pmp", "prince2", "program management", "portfolio management", "gantt charts", "critical path", "scope management", "resource planning", "budget management", "forecasting", "roadmapping", "okrs", "kpis", "risks", "risk mitigation", "milestone tracking", "ms project", "basecamp", "clickup", "monday.com"], "Process"),
    "product management": (["product strategy", "roadmap", "prd", "requirements gathering", "user research", "competitive analysis", "market research", "product-market fit", "pricing strategy", "user personas", "customer journey mapping", "feature prioritization", "product analytics", "mixpanel", "amplitude"], "Product"),
    "business analysis": (["requirement analysis", "gap analysis", "process mapping", "business process reengineering", "bpr", "swot", "stakeholder interviews", "use cases", "uml", "bpmn", "visio", "data flow diagrams"], "Business"),
    "sales": (["b2b sales", "b2c sales", "lead generation", "cold calling", "crm", "salesforce", "hubspot", "pipeline management", "quota", "account management", "upselling", "cross-selling", "territory management", "inside sales", "field sales", "solution selling", "consultative selling", "negotiation", "closing deals"], "Business"),
    "marketing": (["digital marketing", "seo", "sem", "ppc", "google ads", "facebook ads", "meta ads", "content marketing", "content strategy", "copywriting", "email marketing", "mailchimp", "social media marketing", "influencer marketing", "brand management", "branding", "growth marketing", "growth hacking", "affiliate marketing", "marketing automation", "google analytics", "ga4", "conversion rate optimization", "cro", "campaign management", "event marketing", "product marketing", "market research", "competitor analysis"], "Marketing"),
    "finance/accounting": (["financial analysis", "financial modeling", "fp&a", "budgeting", "forecasting", "variance analysis", "gaap", "ifrs", "accounts payable", "accounts receivable", "general ledger", "reconciliation", "bookkeeping", "quickbooks", "sap fico", "oracle financials", "taxation", "audit", "internal audit", "external audit", "sox compliance", "payroll", "treasury", "cost accounting", "management accounting", "ratio analysis", "cash flow management", "erp", "netsuite"], "Finance"),
    "hr/recruitment": (["recruitment", "talent acquisition", "sourcing", "screening resumes", "onboarding", "employee engagement", "hris", "workday", "successfactors", "performance management", "compensation and benefits", "payroll administration", "hr policies", "labor law", "employee relations", "training and development", "learning and development", "l&d", "succession planning", "workforce planning", "employer branding", "ats", "applicant tracking system", "diversity and inclusion", "d&i", "exit interviews", "grievance handling"], "HR"),
    "customer support": (["customer success", "technical support", "helpdesk", "service desk", "zendesk", "freshdesk", "intercom", "sla management", "ticketing system", "escalation management", "csat", "nps", "customer retention", "churn reduction", "account management"], "Support"),
    "operations": (["supply chain", "logistics", "inventory management", "procurement", "vendor management", "demand planning", "warehouse management", "wms", "distribution", "fleet management", "six sigma", "lean manufacturing", "kaizen", "5s", "tpm", "quality control", "quality assurance", "iso 9001", "process improvement", "continuous improvement", "capacity planning", "scheduling", "dispatch", "last-mile delivery", "demand forecasting"], "Operations"),
    "teaching/training": (["curriculum development", "instructional design", "e-learning", "lesson planning", "classroom management", "assessment design", "rubrics", "edtech", "lms", "moodle", "blackboard", "canvas", "mentoring students", "corporate training", "workshop facilitation", "subject matter expertise", "pedagogy", "andragogy", "blended learning", "gamification"], "Education"),
    "healthcare": (["patient care", "clinical", "ehr", "emr", "epic", "cerner", "hipaa compliance", "medical coding", "icd-10", "cpt", "phlebotomy", "triage", "medication administration", "vital signs", "electronic health records", "telehealth", "medical terminology", "clinical research", "gcp guidelines", "pharmacovigilance", "regulatory affairs", "fda submissions", "clinical trials", "drug safety", "nursing", "care coordination", "medical writing"], "Healthcare"),
    "legal": (["contract law", "litigation", "legal research", "legal drafting", "compliance", "corporate law", "ip law", "intellectual property", "patents", "trademarks", "m&a due diligence", "nda", "sla drafting", "employment law", "data privacy", "gdpr compliance", "ccpa", "policy drafting", "regulatory compliance", "court filings", "discovery", "e-discovery", "westlaw", "lexisnexis"], "Legal"),
    "design": (["graphic design", "adobe photoshop", "illustrator", "indesign", "after effects", "premiere pro", "motion graphics", "video editing", "typography", "color theory", "branding", "logo design", "wireframing", "prototyping", "adobe xd", "invision", "design systems", "design tokens", "atomic design", "information architecture", "user flows", "journey mapping", "usability testing", "heuristic evaluation", "interaction design", "service design", "3d modeling", "blender", "maya", "cinema 4d", "autocad", "solidworks", "revit", "sketchup", "industrial design"], "Design"),
    "writing/content": (["technical writing", "content creation", "blogging", "editing", "proofreading", "copywriting", "scriptwriting", "journalism", "research", "fact-checking", "ap style", "chicago style", "grammar", "localization", "transcreation", "ghostwriting", "white papers", "case studies", "documentation", "api documentation"], "Content"),
    "networking": (["tcp/ip", "dns", "dhcp", "vpn", "firewalls", "routing", "switching", "ospf", "bgp", "subnetting", "vlan", "cisco", "ccna", "ccnp", "network security", "sd-wan", "load balancing", "cdn", "http", "https", "ssl/tls", "ip addressing", "packet analysis", "network troubleshooting", "wireless networking", "wifi 6"], "Networking"),
    "hardware": (["pcb design", "circuit design", "verilog", "vhdl", "fpga", "asic", "signal processing", "digital signal processing", "dsp", "analog circuits", "power electronics", "motor control", "schematic capture", "altium", "eagle cad", "oscilloscope", "multimeter", "soldering", "embedded c", "microcontrollers", "arm", "stm32", "esp32", "avr", "pic", "ble", "bluetooth low energy", "zigbee", "lora", "nfc", "rfid", "can bus", "modbus", "uart", "spi", "i2c"], "Hardware"),
}

# Precomputed alias -> canonical map (longest alias wins on overlap).
ALIAS_MAP: dict[str, str] = {}
for _canonical, (_aliases, _cat) in TAXONOMY.items():
    ALIAS_MAP[_canonical] = _canonical
    for _alias in _aliases:
        ALIAS_MAP[_alias] = _canonical


# A specific skill also proves its umbrella skill: a Megatron-LM user knows
# distributed training, a pentester knows security, a Slurm admin knows HPC.
IMPLIES: dict[str, list[str]] = {
    "pytorch": ["deep learning"],
    "megatron-lm": ["distributed training", "deep learning"],
    "distributed training": ["deep learning"],
    "llm pretraining": ["deep learning"],
    "llm post-training": ["deep learning", "nlp"],
    "offensive security": ["security"],
    "reverse engineering": ["security"],
    "vulnerability research": ["security"],
    "detection engineering": ["security"],
    "security frameworks": ["security"],
    "ctf": ["security"],
    "slurm": ["hpc"],
    "mpi": ["hpc"],
    "infiniband": ["hpc"],
    "parallel file systems": ["hpc"],
    "gpu cluster management": ["hpc"],
}


def match_skills(text: str) -> list[str]:
    """Return the set of canonical skills found in `text` (normalized)."""
    found: list[str] = []
    for alias, canonical in ALIAS_MAP.items():
        if _contains_skill(text, alias):
            if canonical not in found:
                found.append(canonical)
    for skill in list(found):
        for implied in IMPLIES.get(skill, []):
            if implied not in found:
                found.append(implied)
    return found


def _contains_skill(text: str, needle: str) -> bool:
    """Whole-word-ish containment with punctuation tolerance."""
    pattern = r"(?<![a-z0-9+#.])" + re.escape(needle).replace(r"\ ", r"[ ]?") + r"(?![a-z0-9+#.])"
    return re.search(pattern, text) is not None


import re  # noqa: E402  (used above; kept at bottom to keep table readable)
