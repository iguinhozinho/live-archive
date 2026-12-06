# Checklist de lancamento

## Antes de compartilhar o codigo

- [ ] Confirmar a licenca com os titulares do codigo e preservar avisos de terceiros.
- [ ] Revisar licencas/avisos das dependencias antes de distribuir imagem; consultar
  `UPSTREAMS.md` e repetir a revisao sempre que os locks forem atualizados.
- [ ] Exportar para um diretorio novo, revisar os arquivos e conferir segredos
  em todos os commits que serao enviados. Nao reutilizar o historico privado.
- [ ] Revogar credenciais que tenham sido compartilhadas fora da instalacao.

## Validacao sem credenciais

- [ ] Rodar o workflow Verify Docker image no commit candidato. Ele valida
  Compose, Redis apos recriacao, registro da tarefa no Celery, rotas do painel
  e arquivamento sintetico. Uma compilacao local nao substitui essa execucao.
- [ ] Confirmar que o painel usa loopback por padrao na instalacao candidata.
- [ ] Confirmar que dependencias Python estao dentro das faixas de
  `requirements-direct.txt`, e que binarios do container nao usam URLs flutuantes.

## Validacao em ambiente de teste

- [ ] Usar uma transmissao propria ou autorizada para comparar inicio, fim,
  duracao, audio e resolucao com a gravacao produzida.
- [ ] Confirmar separadamente polling e, se configurado, o push opcional.
- [ ] Conferir o upload em um destino de teste e a preservacao da copia local
  diante de falhas. Nao usar a fila ou o acervo de producao para esse teste.
