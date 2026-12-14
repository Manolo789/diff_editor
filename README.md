# diff_editor

Editor gráfico minimalista para arquivos `.diff` / `.patch` em formato unificado, que trabalha **bloco a bloco** (hunk a hunk) e **recalcula os cabeçalhos `@@ -a,b +c,d @@` automaticamente** enquanto você edita.

Chega de `corrupt patch at line N` depois de apagar ou acrescentar uma linha no diff.

## Recursos

- **Carregamento sob demanda:** ao abrir, o arquivo é lido uma única vez só para registrar a posição (offset em bytes) de cada cabeçalho `@@`. O conteúdo de um bloco só é lido do disco quando você o abre, e apenas os blocos editados ficam na memória. Funciona com diffs muito grandes.
- **Cores:** remoções (`-`) em vermelho, adições (`+`) em verde, contexto neutro, `\ No newline at end of file` em cinza e linhas sem prefixo válido destacadas em amarelo.
- **Números de linha:** uma calha lateral mostra o número de linha antigo e o novo de cada linha do bloco.
- **Cabeçalho ao vivo:** as contagens e a linha inicial nova são recalculadas a cada edição. Quando um bloco muda de tamanho, o `+linha_nova` dos blocos seguintes do mesmo arquivo é ajustado.
- **Integração com o patchutils:** as contagens são feitas pelo `recountdiff`, chamado bloco a bloco via entrada padrão. Se ele não estiver instalado, o editor usa uma contagem interna com as mesmas regras.
- **Correção de diffs já quebrados:** blocos cujo cabeçalho original estava errado são marcados com ⚠ e corrigidos ao salvar.
- **Gravação segura:** o arquivo é regravado em streaming para um arquivo temporário e só então substitui o original. Apenas os blocos alterados e os cabeçalhos afetados mudam; todo o resto é copiado byte a byte.
- **Verificação:** o botão *Verificar (recountdiff)* roda o `recountdiff` sobre o arquivo salvo e informa se algum cabeçalho diverge.
- Suporta diffs do `git diff`, do `git format-patch` e do `diff -u`, com finais de linha LF ou CRLF, codificação UTF-8 ou Latin-1.

## Requisitos

- Python 3.8 ou superior, com Tkinter.
- [patchutils](https://github.com/twaugh/patchutils) (recomendado; sem ele, o editor usa a contagem interna).

| Sistema | Instalação |
|---|---|
| Debian / Ubuntu | `sudo apt install python3-tk patchutils` |
| Fedora | `sudo dnf install python3-tkinter patchutils` |
| Arch Linux | `sudo pacman -S tk patchutils` |
| macOS (Homebrew) | `brew install python-tk patchutils` |
| Windows | Python do python.org (já inclui Tkinter) + patchutils via [MSYS2](https://www.msys2.org/) (`pacman -S patchutils`) ou Cygwin. O `recountdiff` é um script Perl, então o `perl` precisa estar no `PATH`. |

Para compilar o patchutils a partir do código-fonte:

```bash
git clone https://github.com/twaugh/patchutils
cd patchutils
./bootstrap && ./configure && make && sudo make install
```

## Uso

```bash
python3 diff_editor.py meu.diff
```

Opções:

| Opção | Descrição |
|---|---|
| `arquivo` | Arquivo `.diff` / `.patch` a abrir (opcional; também é possível abrir pelo botão *Abrir*). |
| `--recountdiff CAMINHO` | Caminho do executável `recountdiff`, se ele não estiver no `PATH`. |

Também é possível indicar o `recountdiff` pela variável de ambiente `RECOUNTDIFF`.

## Atalhos

| Atalho | Ação |
|---|---|
| `Ctrl+O` | Abrir |
| `Ctrl+S` | Salvar |
| `Ctrl+Shift+S` | Salvar como |
| `Alt+↓` / `Alt+↑` (ou `Ctrl+PgDn` / `Ctrl+PgUp`) | Próximo / bloco anterior |
| `Ctrl+G` | Ir para o bloco nº |
| `Ctrl+1` | Transformar a(s) linha(s) selecionada(s) em contexto (` `) |
| `Ctrl+2` | Transformar em remoção (`-`) |
| `Ctrl+3` | Transformar em adição (`+`) |
| `Ctrl+Z` / `Ctrl+Y` | Desfazer / refazer |
| `F1` | Ajuda |

No macOS, `Cmd` também funciona no lugar de `Ctrl`.

## Dicas de edição

- **Desistir de uma adição:** apague a linha `+`.
- **Desistir de uma remoção:** troque o `-` por espaço (`Ctrl+1`), transformando a linha em contexto.
- **Descartar um bloco inteiro:** use *Remover bloco*. Se todos os blocos de um arquivo forem removidos, o arquivo inteiro sai do diff.
- **Linhas vazias:** dentro de um bloco, uma linha totalmente vazia conta como contexto. O editor as destaca em amarelo-claro e as grava como `" "` (um espaço).
- **Contexto final:** o `git apply` trata um bloco com menos contexto no fim do que no começo como se estivesse no final do arquivo. Evite acrescentar linhas `+` depois da última linha de contexto de um bloco.
- **Cabeçalho certo não garante aplicação:** o diff ainda precisa corresponder ao arquivo de origem. Teste com `git apply --check meu.diff` ou `patch -p1 --dry-run < meu.diff`.

## Como funciona

1. **Indexação:** o arquivo é percorrido uma vez, linha a linha, guardando em arrays compactos os offsets do cabeçalho, do início e do fim de cada bloco, e a qual arquivo ele pertence. A delimitação dos blocos segue as mesmas regras do `recountdiff`.
2. **Edição:** ao abrir um bloco, só os bytes dele são lidos do disco. A cada alteração, o editor recolore as linhas, conta as linhas antigas e novas e envia o bloco ao `recountdiff` para confirmar a contagem.
3. **Deslocamentos:** a linha inicial nova de cada bloco é calculada como no `recountdiff`: linha inicial antiga + soma de (linhas novas − linhas antigas) dos blocos anteriores do mesmo arquivo, com os ajustes para blocos de contagem zero.
4. **Gravação:** o diff é reescrito em streaming. Arquivos do diff sem nenhum bloco alterado são copiados sem modificação.

## Créditos

Este projeto depende do **[patchutils](https://github.com/twaugh/patchutils)**, de Tim Waugh, uma coleção de ferramentas para manipular patches (`recountdiff`, `rediff`, `filterdiff`, `lsdiff`, `combinediff`, `interdiff` e outras), distribuída sob a GNU General Public License versão 2.

O editor executa o `recountdiff` do patchutils como programa externo para recontar os blocos, e a contagem interna e a regra de deslocamento usadas como alternativa reproduzem o comportamento do `recountdiff`. Agradecimentos a Tim Waugh e a todos os colaboradores do patchutils.

## Licença

Distribuído sob a [GNU General Public License v3.0 ou posterior](https://www.gnu.org/licenses/gpl-3.0.html). Veja o arquivo `LICENSE`.
