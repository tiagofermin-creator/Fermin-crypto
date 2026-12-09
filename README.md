# Fermin Crypto Bot v1.0
Simulação local de ordens com preços públicos Binance Spot em BRL. Não usa credenciais Binance nem envia ordens reais. Cinco módulos funcionais; IA OpenAI opcional apenas para veto de sinais. Sem chave, estratégia determinística.

## Railway pelo celular
1. Extraia o ZIP no app Arquivos. Crie um repositório privado no GitHub e envie os arquivos da pasta para a raiz (incluindo Dockerfile e railway.json).
2. No Railway, New Project > Deploy from GitHub repo. Selecione o repositório. Use uma única réplica.
3. Adicione um volume persistente montado em /data antes de iniciar. Em Variables, configure os valores de .env.example (sem comentários). Não envie segredos ao GitHub.
4. Em Networking, gere um domínio somente se aceitar que o painel de simulação ficará público; não há autenticação nesta versão. Não exponha dados pessoais. O endpoint /health permite verificar a execução.
5. Opcional: configure OPENAI_API_KEY nas variáveis protegidas. A API é cobrada separadamente; sem ela não há chamadas de IA.
6. Consulte /status ou a página inicial. Verifique updated e error; health indica que o servidor está ativo, não que o mercado está acessível.

## Regras
Capital R$100; alvo 1000%; stop 1,5% sobre preço; limite diário 10% do patrimônio no início do dia UTC. Uma posição por vez, até 25% do patrimônio; taxa fictícia de 0,1% por lado. O limite diário bloqueia novas compras até o próximo dia UTC. Monitoramento a cada 120 segundos; até oito pares BRL líquidos, não todas as moedas. Sem execução intraperíodo, slippage, livro de ofertas ou validação de lotes reais. Stops podem ser ultrapassados. Falhas de rede interrompem o ciclo. Se a Binance bloquear a região do servidor, não contorne a restrição: use uma região permitida. O alvo elevado pode nunca ser atingido. Não há saída por tempo nesta versão.

## Local
Instale requirements.txt, configure DB_PATH=./bot.sqlite e execute python bot.py. Acesse localhost:8080. Variáveis de ambiente são lidas na inicialização; .env.example não é carregado automaticamente. Não altere capital esperando reiniciar um saldo persistido. Para nova simulação, pare o serviço e use outro DB_PATH.

## Limitações
Não é Binance Testnet: é paper trading com contabilidade própria. Não há Telegram, PostgreSQL, autenticação ou negociação real. SQLite exige volume persistente. Hospedagem e IA podem custar mais que o capital. Estratégia experimental sem backtest ou evidência de rentabilidade.
