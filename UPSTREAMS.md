# Pesquisa de APIs e projetos relacionados

Pesquisa consultada em 5 de dezembro de 2026. Esta nota registra referências para orientar decisões; não significa que o projeto dependa desses serviços ou projetos.

## API oficial da Meta

A referência `IG User Live Media` descreve uma consulta somente de leitura. O changelog da Meta contextualiza o recurso para lives transmitidas por usuários do app. Portanto, isso não parece ser uma API geral para descobrir e arquivar a live de qualquer perfil público. Essa conclusão é uma inferência a partir do escopo documentado; elegibilidade, permissões e acesso dependem da configuração aprovada pela Meta.

- [Referência: IG User Live Media](https://developers.facebook.com/docs/graph-api/reference/shadow-ig-user/live_media/)
- [Changelog: Instagram Live Videos](https://developers.facebook.com/docs/graph-api/changelog/ooc-changes/nov-9-2021)

## `instarec`

Revisão de código feita em 5 de dezembro de 2026 no upstream `qwer-lives/instarec`, commit `b7be145`, release `v2.1.0`.

### O que faz diferente

- `mpd.py` interpreta o MPD e escolhe separadamente as representações de vídeo e áudio com maior `bandwidth`, registrando ID, resolução, frame rate, codec e bitrate. Há opção para preferir IDs específicos. Isso torna a escolha auditável, mas “maior bitrate” não é uma garantia universal de maior resolução ou melhor imagem: é necessário comparar a representação selecionada com o MPD e o arquivo final.
- `io.py`, `live.py` e `past.py` baixam os segmentos DASH por timestamp. Vídeo e áudio do mesmo timestamp são requisitados em paralelo e só são acrescentados aos arquivos temporários se ambos chegarem. O vídeo e o áudio ficam em trilhas separadas até a finalização; o FFmpeg faz mux com `-c copy`, sem reencodar.
- `past.py` tenta recuperar segmentos anteriores usando `publishFrameTime` quando existe, identifica o próximo timestamp a partir do `sidx` e procura lacunas com requisições `HEAD`. A recuperação depende de os segmentos continuarem acessíveis e de a URL assinada ainda funcionar; não é um “live-from-start” garantido nem consegue recriar segmentos removidos do CDN.
- O resumo de gravação guarda as representações escolhidas, bytes por janela, segmentos esperados/escritos e intervalos ausentes. Isso oferece diagnóstico mais específico que apenas duração e tamanho do MKV.
- Os downloads têm retries com backoff para erros transitórios e tratam `404` de segmento como indisponível sem repetir. A release `v1.7.1` corrigiu a perda do último segmento encontrado na busca final do manifest.

Essa arquitetura é uma candidata real a resolver problemas do nosso caminho de captura por FFmpeg/yt-dlp: reduz a caixa-preta do downloader, separa as trilhas e fornece evidência por segmento. Ela **não prova** que o áudio repetido desaparecerá. Áudio duplicado que já venha no segmento de origem, timestamp A/V incoerente no MPD ou lacunas reais do CDN também podem continuar no resultado. A validação precisa comparar os segmentos e as trilhas com uma gravação real problemática, além de verificar sync e duração depois do mux.

O caminho FFmpeg do arquivo agora seleciona separadamente vídeo e áudio pelo maior `variant_bitrate` anunciado, usando a resolução como desempate para vídeo; quando o MPD não expõe banda, usa o bitrate detectado e depois a resolução. A análise e o relatório de qualidade usam a representação de maior banda como referência, em vez de chamar automaticamente a maior resolução de “melhor”. O relatório também estima bitrate de vídeo e áudio separadamente somando os tamanhos dos pacotes do ffprobe; a comparação com MPD é vídeo contra vídeo, sem deixar o áudio inflar o valor. Essa taxa é uma média sobre a duração do arquivo, não bitrate instantâneo nem prova de qualidade visual/sonora. As melhorias tornam a escolha e a auditoria mais claras, mas ainda não recuperam segmentos ausentes nem detectam conteúdo de áudio repetido com timestamps contínuos.

Fontes de código revisadas: [parser MPD](https://github.com/qwer-lives/instarec/blob/main/instarec/mpd.py), [download de segmentos](https://github.com/qwer-lives/instarec/blob/main/instarec/io.py), [captura ao vivo](https://github.com/qwer-lives/instarec/blob/main/instarec/live.py), [recuperação anterior](https://github.com/qwer-lives/instarec/blob/main/instarec/past.py), [mux/limpeza](https://github.com/qwer-lives/instarec/blob/main/instarec/merger.py) e [watcher FBNS](https://github.com/qwer-lives/instarec/blob/main/instarec/instagram/watcher.py).

### Watcher/FBNS e risco para as contas

`instarec watch` foi introduzido em `v2.0.0`. É um watcher FBNS escrito em Python, mas não é um fallback completo: requer autenticação por credenciais móveis (cookies de navegador não bastam), a conta precisa seguir o alvo e ter notificações de live habilitadas, e o README avisa que lives iniciadas enquanto a conexão está caída podem ser perdidas. A primeira conexão faz uma consulta para lives já em andamento; depois disso o watcher depende dos pushes. O projeto também exige apenas um watcher por sessão, pois duas conexões usando o mesmo `session.json` podem desconectar uma à outra.

Portanto, o modelo pode se encaixar conceitualmente numa conta exclusivamente notificadora, mas **não** se deve compartilhar a sessão dela com o listener Node atual, iniciar dois watchers com o mesmo arquivo de sessão, nem assumir que a troca de biblioteca evitará checkpoint/login_required. `instarec` usa `aiograpi` e gerencia sessão/autenticação; isso ainda é automação sobre interfaces privadas do Instagram. Não foi instalado, conectado a contas nem testado contra a VPS nesta pesquisa.

### Releases e maturidade

- `v2.0.0` adicionou watcher FBNS e API Python (`StreamDownloader`, `RecordOptions`, `summary()` e preview), mudou o login para `aiograpi`, passou a exigir Python 3.11+ e trouxe mudanças incompatíveis na CLI.
- `v2.1.0` adicionou `audio_preview`; não muda o mecanismo principal de gravação.
- O repositório tinha 47 commits, um mantenedor visível e zero issues abertas na consulta. É ativo e tecnicamente útil, mas pequeno; não deve ser tratado como uma API oficial ou uma garantia de disponibilidade.
- A suíte upstream tem testes para IO, busca de segmentos anteriores e watcher, mas não há módulos dedicados a testar o parser/seleção de representações MPD nem o muxer. Para o nosso uso, precisamos acrescentar fixtures MPD próprias e testes de saída A/V antes de confiar nele.
- O upstream declara GPL-3.0-or-later no `pyproject.toml` e fornece um arquivo `LICENSE`. A cópia pública deste projeto não tem `LICENSE` na raiz. Antes de incorporar código ou distribuir um produto que dependa diretamente dele, é necessário decidir/licenciar o nosso projeto e revisar compatibilidade e obrigações GPL. Nesta etapa, usamos os achados como pesquisa, sem copiar ou adicionar a dependência.

### Auditoria dos forks

Consulta à API pública do GitHub em 5 de dezembro de 2026: entre os forks que puderam ser comparados, [`panumas993-glitch/instarec`](https://github.com/qwer-lives/instarec/compare/main...panumas993-glitch:main) era o único com commits exclusivos (dois; 15 commits atrás do upstream). A mudança própria fica em `instarec/instagram/client.py`: usa `curl_cffi` síncrono em thread com retries e tenta `aiohttp` quando `curl_cffi` não está instalado, motivada por falha de DNS/timeout relatada em Windows. Não altera parsing do MPD, download de segmentos, sincronização de A/V, recuperação do passado ou mux; portanto, não é uma correção para os nossos defeitos de áudio/arquivo. O fallback `aiohttp` também muda o transporte/TLS e o próprio fork avisa que o Instagram pode rejeitar essas requisições.

Os forks [`F1atCat`](https://github.com/F1atCat/instarec), [`alongkornmai-ui`](https://github.com/alongkornmai-ui/instarec) e [`ankit0183`](https://github.com/ankit0183/instarec) não tinham commits exclusivos na comparação e estavam 22, 22 e 24 commits atrás, respectivamente. Um quinto registro listado pela API (`HellSecurtiy/instarec`) retornou 404 na consulta. Não encontrei nesses forks uma implementação de captura ou correção A/V superior ao upstream. A página de [forks do repositório](https://github.com/qwer-lives/instarec/network/members) pode mudar depois desta data.

### Decisao e validacao local

O checkout publico agora tem um capturador DASH proprio em `dash_segment_capture.py`, sem copiar arquivos/codigo do `instarec` nem adicionar a biblioteca GPL como dependencia. O backend fica habilitado por padrao para manifests suportados e o gravador FFmpeg existente continua como fallback quando a estrutura DASH nao pode ser interpretada sem adivinhacao. Ele escolhe maior banda anunciada por faixa, correlaciona timestamps A/V com tolerancia maxima curta (250 ms e limitada a um quarto do segmento), deduplica posicoes, preserva fragmentos em falha de mux e grava relatorio sem URLs assinadas.

A validacao local passou em fixtures MPD do usuario (432x768 anunciado, sem variante 720p/1080p naquele manifest), testes unitarios de pre-roll, alinhamento, deduplicacao e fallback, e um teste ponta a ponta com segmentos fMP4 sinteticos gerados pelo FFmpeg: o MKV resultante com audio/video e duracao de 4 s passou no `ffprobe`. Isso testa a implementacao e o mux, mas **nao prova** que uma proxima live real nao tera gaps, repeticao de conteudo ja presente nos segmentos ou limite de resolucao imposto pelo Instagram/CDN. O proximo criterio de aceite e comparar o relatorio `.segments.json`, o arquivo e a mesma live de referencia.

O watcher FBNS do Instarec continua sendo um estudo separado: exige uma sessao exclusiva e permissoes/notificacoes especificas, nao substitui polling e nao foi ativado neste patch. Nao reutilize a mesma sessao em dois watchers.

## `yt-dlp` e FFmpeg

O [yt-dlp](https://github.com/yt-dlp/yt-dlp) continua sendo o extrator usado pelo projeto; FFmpeg/ffprobe cuidam da captura e da validação do contêiner. Essas ferramentas não conseguem recuperar quadros ou áudio que não chegaram no manifest/segmentos recebidos. A qualidade final depende da variante que o Instagram entrega à sessão e da continuidade dos segmentos, então resolução, bitrate, gaps e trilhas precisam ser medidos no arquivo, não presumidos pelo player.

Na consulta de 5 de dezembro de 2026, a release oficial listada mais recente era `2026.11.23` (commit `6f73a8d`). O PyPI mostra atestação de publicação pelo GitHub Actions, mas também sinaliza mudança de proveniência porque a configuração passou do workflow de nightly para o workflow de release. Isso é uma mudança de cadeia de publicação, não evidência de comprometimento. O lock atual exige hashes; antes de atualizar, conferir a release e a atestação do artefato e manter a auditoria de dependências com hashes obrigatórios.

A opção `--live-from-start` do README oficial do `yt-dlp` é explicitamente limitada a YouTube, Twitch, TVer, mellow-fan e WhoWatch. Ela não é suportada para Instagram e por isso não deve ser exposta na configuração nem passada ao processo. Um tópico arquivado do Reddit sugere extrair o MPD e usar Streamlink, mas os relatos são antigos e anedóticos; não substituem teste reproduzível e não demonstram melhor qualidade ou menor risco de bloqueio.

### Política de reparo de áudio

Auditoria do finalizador em 5 de dezembro de 2026 encontrou `AUDIO_REPAIR_ENABLED=true` como padrão. Isso forçava todas as gravações a decodificar/reencodar áudio para AAC 128 kbps usando `aresample=async=1:min_hard_comp=0.100:first_pts=0`, mesmo sem evidência de descontinuidade. A documentação oficial descreve `aresample=async` como ajuste que pode esticar/encolher áudio, preencher silêncio ou remover amostras para fazê-lo seguir timestamps; não é cópia transparente nem detector de conteúdo duplicado. O padrão foi alterado para preservar a trilha de áudio por stream copy. O reparo segue disponível explicitamente para A/B controlado.

- [FFmpeg filters: aresample](https://ffmpeg.org/ffmpeg-filters.html#aresample)
- [FFmpeg resampler: opção async](https://ffmpeg.org/ffmpeg-resampler.html)

- [Release oficial `2026.11.23`](https://github.com/yt-dlp/yt-dlp/releases/tag/2026.11.23)
- [Metadados e atestação no PyPI](https://pypi.org/project/yt-dlp/2026.11.23/)
- [README oficial do yt-dlp: opção `--live-from-start`](https://github.com/yt-dlp/yt-dlp#download-options)
- [Releases do instarec](https://github.com/qwer-lives/instarec/releases)
- [Discussão arquivada no Reddit sobre MPD/Streamlink](https://www.reddit.com/r/youtubedl/comments/1esw0ap/ytdlp_for_instagram_livestreams/)

## Licenças de dependências

O lock Python atual inclui dependências com termos que precisam acompanhar uma distribuição do container: `python-telegram-bot` declara LGPL-3.0-only, `certifi` declara MPL-2.0 e `pycurl` declara LGPL-2.1-only OR MIT. Isso não determina a licença deste projeto nem significa incompatibilidade automática; a release precisa preservar os avisos/licenças aplicáveis e revisar qualquer alteração do lock.

- [Metadados oficiais do python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot/blob/master/pyproject.toml)
- [Licença oficial do certifi](https://github.com/certifi/python-certifi/blob/master/LICENSE)
- [Metadados oficiais do PycURL](https://github.com/pycurl/pycurl/blob/master/pyproject.toml)

## Decisões para este projeto

- Não adicionar uma segunda API não oficial nem outra conta de monitoramento só por parecer uma solução completa.
- Manter captura e validação mensuráveis, preservando arquivos suspeitos para revisão.
- Avaliar qualquer novo watcher primeiro em teste offline; exigir revisão de licença, autenticação e risco para contas antes de produção.
