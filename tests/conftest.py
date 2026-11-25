"""测试和运行环境隔离：不管 shell 里、.env 里配了什么，测试一律用内存存储、mock 模型，不连任何外部服务。
需要别的模式的用例自己用 monkeypatch 设置。"""

import os

for _k in [k for k in os.environ if k.startswith("KRISTAL_LLM_") or k in ("KRISTAL_STORAGE", "KRISTAL_PIPELINE")]:
    del os.environ[_k]
os.environ["KRISTAL_LLM_PROVIDER"] = "mock"
os.environ["KRISTAL_STORAGE"] = "memory"
os.environ["KRISTAL_PIPELINE"] = "off"
# 不往 langfuse 上报：.env 里的凭证不能让单测真连平台
for _k in ("KRISTAL_LANGFUSE_PUBLIC_KEY", "KRISTAL_LANGFUSE_SECRET_KEY", "KRISTAL_LANGFUSE_SECRET_KEY_KMS_KEY_ID"):
    os.environ[_k] = ""
