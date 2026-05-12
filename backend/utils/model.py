import os
import json
import time
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Type

import openai
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.tools import BaseTool
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_openai import ChatOpenAI
from pydantic import BaseModel
from dotenv import load_dotenv

# Robust .env loading: try local, then project root
_this_file = Path(__file__).resolve()
_project_root = _this_file.parents[2]
_env_candidates = [
    Path.cwd() / ".env",
    _project_root / "backend" / ".env",
    _project_root / ".env",
]
for _p in _env_candidates:
    try:
        if _p.exists():
            load_dotenv(dotenv_path=_p, override=False)
            break
    except Exception:
        pass

DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", None)
api_key = os.getenv("OPENAI_API_KEY", None)
base_url = os.getenv("OPENAI_BASE_URL", None)
METRIC_EXTRACTION_MODEL = os.getenv("METRIC_EXTRACTION_MODEL") or DEFAULT_MODEL
FINANCIAL_PLANNER_MODEL = os.getenv("FINANCIAL_PLANNER_MODEL") or DEFAULT_MODEL
ANALYSIS_MODEL = os.getenv("ANALYSIS_MODEL") or DEFAULT_MODEL
SYNTHESIZER_MODEL = os.getenv("SYNTHESIZER_MODEL") or DEFAULT_MODEL
GENERAL_CHAT_MODEL = os.getenv("GENERAL_CHAT_MODEL") or DEFAULT_MODEL


ROLE_MODEL_MAP = {
    "financial_planner": FINANCIAL_PLANNER_MODEL,
    "analysis": ANALYSIS_MODEL,
    "synthesizer": SYNTHESIZER_MODEL,
    "general_chat": GENERAL_CHAT_MODEL,
}

def get_model_for_role(role: str) -> str:
    """根据角色返回对应模型名，fallback 到 DEFAULT_MODEL。"""
    return ROLE_MODEL_MAP.get(role, DEFAULT_MODEL)


def get_raw_openai_client() -> openai.OpenAI:
    """返回配置好的原始 OpenAI 客户端，供需要直接调用 OpenAI API 的场景使用。"""
    return openai.OpenAI(api_key=api_key, base_url=base_url)

def _extract_json_object(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start : end + 1])
        raise


def call_metric_extraction_llm(
    *,
    system_prompt: str,
    payload: dict,
    timeout_s: int = 180,
) -> dict:
    """Call the configured metric extraction model and return a JSON object."""
    response = get_raw_openai_client().chat.completions.create(
        model=METRIC_EXTRACTION_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
        temperature=0,
        max_tokens=5000,
        response_format={"type": "json_object"},
        timeout=timeout_s,
    )
    return _extract_json_object(response.choices[0].message.content or "{}")


def get_chat_model(
    model_name: str = DEFAULT_MODEL,
    temperature: float = 0,
) -> BaseChatModel:
    """
    We only use the Meituan LongCat model.
    """
    
    return ChatOpenAI(
        model = model_name,
        temperature = temperature,
        api_key = api_key,
        base_url = base_url,
    )
    
def call_llm(
    prompt: str,
    role: Optional[str] = None,
    model: Optional[str] = None,
    system_prompt: Optional[str] = None,
    output_schema: Optional[Type[BaseModel]] = None,
    tools: Optional[List[BaseTool]] = None,
) -> AIMessage:
    
    # System prompt
    final_system_prompt = system_prompt or ""
  
    # Keep the system prompt as an input value so literal JSON braces inside
    # prompts are not interpreted as ChatPromptTemplate variables.
    prompt_template = ChatPromptTemplate.from_messages([
        ("system", "{system_prompt}"),
        ("user", "{prompt}")
    ])

    # Initialize the LLM.
    selected_model = model or (get_model_for_role(role) if role else DEFAULT_MODEL)
    llm = get_chat_model(model_name=selected_model, temperature=0)

    # Add structured output or tools to the LLM.
    runnable = llm
    if output_schema:
        runnable = llm.with_structured_output(output_schema, method = "function_calling")
    elif tools:
        runnable = llm.bind_tools(tools)
  
    chain = prompt_template | runnable
  
    # Retry logic for transient connection errors
    # Broadening exception handling for multiple providers
    for attempt in range(3):
        try:
            return chain.invoke({"system_prompt": final_system_prompt, "prompt": prompt})
        except KeyboardInterrupt:
            # Don't retry on user interrupt, propagate immediately
            raise
        except openai.RateLimitError as e:
            print(f"Rate limit exceeded (attempt {attempt+1}/3): {e}")
            if attempt == 2:
                raise e
            time.sleep(10)
        except Exception as e:
            # We only want to retry on connection/transient errors, but catching generic Exception 
            # for simplicity across providers as they raise different errors.
            # In production, we should catch specific errors from each provider.
            if attempt == 2:  # Last attempt
                raise e
            time.sleep(0.5 * (2 ** attempt))  # 0.5s, 1s backoff


# --- 添加 Embedding 模型管理逻辑 ---

# 配置 Embedding 模型路径
_env_embedding = os.getenv("EMBEDDING_MODEL_PATH")
_default_local_path = _project_root / "backend" / "models" / "bge-small-zh-v1.5"
_chosen_path = Path(_env_embedding) if _env_embedding else _default_local_path

# If the chosen path is relative, anchor it to project root
if not _chosen_path.is_absolute():
    _chosen_path = (_project_root / _chosen_path).resolve()

EMBEDDING_MODEL_PATH = str(_chosen_path)

@lru_cache(maxsize=1)
def get_embedding_model() -> HuggingFaceEmbeddings:
    """
    单例模式获取 Embedding 模型。
    使用 lru_cache 确保多次调用只返回同一个实例，避免内存爆炸和重复加载。
    """
    print(f"Loading embedding model from {EMBEDDING_MODEL_PATH} ...")
    model = HuggingFaceEmbeddings(
        model_name=EMBEDDING_MODEL_PATH,
        model_kwargs={'device': 'cpu'}, # 如果有 GPU 可改为 'cuda'
        encode_kwargs={'normalize_embeddings': True}
    )
    print("Embedding model loaded.")
    return model
