FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py live.py mb_monitor.py mb_execution.py mb_paper.py mb_research.py .
COPY static/painel.html ./static/painel.html
CMD ["python","-u","mb_monitor.py"]
