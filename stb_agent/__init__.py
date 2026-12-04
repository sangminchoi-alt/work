"""STB 테스터를 대체하는 LLM 에이전트.

구성
  device  : adb(키 입력·로그·상태), HDMI 캡처(화면 판정), IR(선택)
  llm     : 사내 OpenAI 호환 엔드포인트(vLLM/Ollama/TGI 등)의 비전 모델
  modes   : scenario / explore / repro (LLM 주도), aging (규칙 기반 + 이상 시 LLM 분석)
"""

__version__ = "0.1.0"
