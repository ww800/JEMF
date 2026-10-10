import ollama

model_name = "qwen2.5-coder:3b"

def test_llm_connect():
    prompt = "写一个简单的python除法函数divide，做好除零异常处理，只输出代码。"
    resp = ollama.generate(
        model=model_name,
        prompt=prompt,
        options={"temperature":0.2}
    )
    print("====模型返回结果====")
    print(resp["response"])


if __name__ == "__main__":
    test_llm_connect()
