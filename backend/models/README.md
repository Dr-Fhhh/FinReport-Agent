# Embedding model directory

This repository does not bundle local embedding weights.

By default, the backend expects a sentence-transformers compatible model at:

`backend/models/bge-small-zh-v1.5`

You can either:

1. Download `BAAI/bge-small-zh-v1.5` (or another compatible local model) into that path, or
2. Set `EMBEDDING_MODEL_PATH` in `backend/.env` to your own local model directory.
