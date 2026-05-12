# Create conda environment, install python and pip
conda create -n FinAgent python=3.11 pip -y
conda activate FinAgent

# Agentic Framework Choice
#    a. Install Microsoft AutoGen agentic framework
#       pip install -U "autogen-agentchat" "autogen-ext[openai]"
#    b. Install Microsoft Semantic Kernel
#       pip install semantic-kernel
#    c. Install LangChain
        pip install langchain
        pip install langchain-openai
        # pip install langchain-anthropic
        # pip install langchain-google-genai