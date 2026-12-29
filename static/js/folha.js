// Fechamento de folha (folha/templates/folha/fechamento.html).
//
// Cálculo do ponto: pede lotes ao servidor até não sobrar ninguém pendente e
// recarrega a página. Em lotes porque o cálculo de todos leva mais de 1
// minuto, mais do que o proxy de produção espera por uma resposta.
//
// Grade: as mudanças ficam só na tela até clicar em "Salvar alterações" (RH/DP,
// vale na hora) ou "Enviar ao RH" (gestor); "Cancelar alterações" desfaz. O
// servidor devolve cada valor já formatado. A do gestor volta ao valor atual,
// com o novo embaixo ("→ 150,00"), até o RH responder. Enter e as setas
// para cima/baixo andam pela coluna, como numa planilha; Esc desfaz o que foi
// digitado.
//
// A aba Vale alimentação (folha/templates/folha/vale_alimentacao.html) usa a
// mesma grade, só com a caixinha do V.A e a última alteração de cada pessoa, e
// salva cada caixinha ao clicar.
document.addEventListener('DOMContentLoaded', function () {
    var competencia = document.querySelector('[data-va-competencia]');
    if (competencia) {
        competencia.addEventListener('change', function () {
            window.location.href = competencia.value;
        });
    }

    var progresso = document.getElementById('calculo-progresso');
    if (progresso) {
        var barra = progresso.querySelector('[data-progresso-barra]');
        var texto = progresso.querySelector('[data-progresso-texto]');
        var erro = progresso.querySelector('[data-progresso-erro]');
        var total = Number(progresso.dataset.total);

        var mostrar = function (restantes) {
            barra.value = total - restantes;
            texto.textContent = 'Faltam ' + restantes + ' de ' + total + '.';
        };

        var calcularLote = function () {
            fetch(progresso.dataset.url, {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'X-CSRFToken': progresso.dataset.csrf, 'X-Requested-With': 'XMLHttpRequest' },
            })
                .then(function (resposta) {
                    // Sessão expirada devolve a página de login (HTML), não JSON.
                    return resposta.json().catch(function () { return {}; }).then(function (dados) {
                        return { ok: resposta.ok, dados: dados };
                    });
                })
                .then(function (resultado) {
                    var dados = resultado.dados;
                    if (!resultado.ok || typeof dados.restantes !== 'number') {
                        erro.textContent = (dados.erro || 'O cálculo parou.') + ' Recarregue a página para continuar de onde parou.';
                        erro.hidden = false;
                        return;
                    }
                    mostrar(dados.restantes);
                    if (dados.restantes > 0) {
                        calcularLote();
                    } else {
                        window.location.reload();
                    }
                })
                .catch(function () {
                    erro.textContent = 'O cálculo parou (sem conexão). Recarregue a página para continuar de onde parou.';
                    erro.hidden = false;
                });
        };

        mostrar(Number(progresso.dataset.restantes));
        calcularLote();
    }

    var grade = document.getElementById('grade-folha');
    if (!grade) return;
    var csrf = grade.dataset.csrf;
    // Barra com Salvar/Enviar e Cancelar (fechamento aberto): com ela, nada é salvo antes do clique.
    var envio = document.getElementById('folha-envio');

    function valorDoCampo(input) {
        return input.type === 'checkbox' ? (input.checked ? '1' : '') : input.value;
    }

    grade.querySelectorAll('input[data-campo]').forEach(function (input) {
        input.dataset.salvo = valorDoCampo(input);
        if (envio) {
            // O navegador pode devolver o que estava digitado ao recarregar: vale o que veio do servidor.
            input.dataset.salvo = input.type === 'checkbox' ? (input.defaultChecked ? '1' : '') : input.defaultValue;
        }
    });

    function atualizarAvisos(linha, avisos) {
        var icone = linha.querySelector('[data-avisos]');
        if (!icone) return;
        icone.title = avisos.join(' ');
        icone.hidden = avisos.length === 0;
        if (avisos.length) {
            linha.setAttribute('data-tem-aviso', '');
        } else {
            linha.removeAttribute('data-tem-aviso');
        }
    }

    // Só na aba Vale alimentação: quem alterou, os filtros da linha e o total de marcados.
    function atualizarValeAlimentacao(linha, input, rastro) {
        var celulaRastro = linha.querySelector('[data-rastro]');
        if (!celulaRastro || input.dataset.campo !== 'vale_alimentacao') return;
        if (rastro) {
            celulaRastro.textContent = rastro;
            linha.setAttribute('data-alterado', '');
        }
        linha.toggleAttribute('data-sem-va', !input.checked);
        var total = document.querySelector('[data-va-marcados]');
        if (total) total.textContent = grade.querySelectorAll('input[data-campo="vale_alimentacao"]:checked').length;
    }

    function atualizarPendente(celula, texto) {
        var marca = celula.querySelector('[data-pendente]');
        if (!texto) {
            if (marca) marca.remove();
            return;
        }
        if (!marca) {
            marca = document.createElement('span');
            marca.className = 'valor-pendente';
            marca.setAttribute('data-pendente', '');
            marca.title = 'Alteração do gestor aguardando o RH';
            celula.appendChild(marca);
        }
        marca.textContent = texto;
    }

    function mostrarErro(celula, input, mensagem) {
        celula.dataset.titulo = celula.title;
        celula.classList.add('is-erro');
        celula.title = mensagem;
        input.setAttribute('aria-invalid', 'true');
    }

    function limparErro(celula, input) {
        if (!celula.classList.contains('is-erro')) return;
        celula.classList.remove('is-erro');
        celula.title = celula.dataset.titulo || '';
        input.removeAttribute('aria-invalid');
    }

    // Promessa com { ok, pendente } ou { ok: false, parar, sessao }: `parar` = as próximas também falhariam.
    function salvar(input) {
        var linha = input.closest('tr[data-url]');
        var celula = input.closest('td');
        limparErro(celula, input);
        celula.classList.remove('is-salvo');
        celula.classList.add('is-salvando');

        return fetch(linha.dataset.url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'X-CSRFToken': csrf, 'X-Requested-With': 'XMLHttpRequest' },
            body: new URLSearchParams({ campo: input.dataset.campo, valor: valorDoCampo(input) }),
        })
            .then(function (resposta) {
                if (resposta.redirected) {
                    // Sessão terminou (1 hora sem uso ou 12 horas de login): o servidor mandou para o login.
                    return { ok: false, sessao: true, dados: { erro: 'Sua sessão terminou e o valor não foi salvo. Recarregue a página e entre de novo.' } };
                }
                return resposta.json().then(function (dados) { return { ok: resposta.ok, dados: dados }; });
            })
            .then(function (resultado) {
                celula.classList.remove('is-salvando');
                var dados = resultado.dados;
                if (!resultado.ok) {
                    mostrarErro(celula, input, dados.erro || 'Não foi possível salvar.');
                    return { ok: false, parar: resultado.sessao, sessao: resultado.sessao };
                }
                if (input.type === 'checkbox') {
                    input.checked = dados.marcado;
                } else {
                    input.value = dados.texto;
                }
                input.dataset.salvo = valorDoCampo(input);
                celula.classList.toggle('is-editada', dados.editado);
                celula.title = dados.titulo;
                celula.classList.add('is-salvo');
                setTimeout(function () { celula.classList.remove('is-salvo'); }, 1200);
                atualizarPendente(celula, dados.pendente);
                atualizarAvisos(linha, dados.avisos);
                atualizarValeAlimentacao(linha, input, dados.rastro);
                return { ok: true, pendente: !!dados.pendente };
            })
            .catch(function () {
                celula.classList.remove('is-salvando');
                mostrarErro(celula, input, envio
                    ? 'Não foi possível salvar. Confira a conexão e tente de novo.'
                    : 'Não foi possível salvar. Recarregue a página e tente de novo.');
                return { ok: false, parar: true };
            });
    }

    grade.addEventListener('change', function (evento) {
        var input = evento.target.closest('input[data-campo]');
        if (input && !envio && valorDoCampo(input) !== input.dataset.salvo) salvar(input);
    });

    var atualizarEnvio = envio ? prepararEnvio() : function () {};

    // Junta as mudanças da grade e manda (ou desfaz) todas de uma vez.
    function prepararEnvio() {
        var doGestor = envio.dataset.envio === 'enviar';
        var verbo = doGestor ? 'enviar' : 'salvar';
        var feita = doGestor ? 'enviada' : 'salva';
        var destino = doGestor ? ' ao RH.' : '.';
        var texto = envio.querySelector('[data-envio-texto]');
        var botaoEnviar = envio.querySelector('[data-envio-enviar]');
        var botaoCancelar = envio.querySelector('[data-envio-cancelar]');
        var campos = Array.prototype.slice.call(grade.querySelectorAll('input[data-campo]:not(:disabled)'));
        var chaveRascunho = grade.dataset.rascunho;
        var enviando = false;
        var guardado = false;

        function naoEnviados() {
            return campos.filter(function (input) { return valorDoCampo(input) !== input.dataset.salvo; });
        }

        function escrever(mensagem, classe) {
            texto.textContent = mensagem;
            texto.classList.toggle('is-pendente', classe === 'is-pendente');
            texto.classList.toggle('is-erro', classe === 'is-erro');
        }

        function contar(total) {
            return total + (total === 1 ? ' alteração' : ' alterações');
        }

        function atualizar() {
            var total = 0;
            campos.forEach(function (input) {
                var mudou = valorDoCampo(input) !== input.dataset.salvo;
                input.closest('td').classList.toggle('is-nao-enviada', mudou);
                if (mudou) total += 1;
            });
            botaoEnviar.disabled = botaoCancelar.disabled = enviando || !total;
            if (total) {
                escrever(contar(total) + ' não ' + feita + (total === 1 ? '' : 's') + destino, 'is-pendente');
            } else {
                escrever('Nenhuma alteração para ' + verbo + '.');
            }
        }

        function identificar(input) {
            return input.closest('tr').dataset.url + '|' + input.dataset.campo;
        }

        // A sessão terminou no envio: guarda o que falta nesta aba, para voltar à grade depois do login.
        function guardarRascunho() {
            var rascunho = {};
            naoEnviados().forEach(function (input) { rascunho[identificar(input)] = valorDoCampo(input); });
            try {
                sessionStorage.setItem(chaveRascunho, JSON.stringify(rascunho));
                guardado = true;
            } catch (erro) { /* sem sessionStorage: continua valendo o aviso ao sair da página */ }
        }

        function esquecerRascunho() {
            if (!guardado) return;
            guardado = false;
            sessionStorage.removeItem(chaveRascunho);
        }

        function devolverRascunho() {
            try {
                var rascunho = JSON.parse(sessionStorage.getItem(chaveRascunho)) || {};
                sessionStorage.removeItem(chaveRascunho);
            } catch (erro) {
                return;
            }
            campos.forEach(function (input) {
                var valor = rascunho[identificar(input)];
                if (valor === undefined) return;
                if (input.type === 'checkbox') {
                    input.checked = valor === '1';
                } else {
                    input.value = valor;
                }
            });
        }

        function terminar(enviadas, falhas, resultado) {
            enviando = false;
            grade.inert = false;
            atualizar();
            var restam = naoEnviados().length;
            var ja = enviadas ? contar(enviadas) + ' ' + feita + (enviadas === 1 ? '' : 's') + destino + ' ' : '';
            if (resultado.sessao) {
                guardarRascunho();
                escrever(ja + 'Sua sessão terminou. Recarregue a página e entre de novo' + (guardado
                    ? ': o que falta ' + verbo + ' volta para a grade.' : '.'), 'is-erro');
            } else if (resultado.parar) {
                escrever(ja + contar(restam) + ' por ' + verbo + ': confira a conexão e tente de novo.', 'is-erro');
            } else if (falhas.length) {
                escrever(ja + contar(falhas.length) + ' com erro, em vermelho: passe o mouse para ver o motivo, corrija e tente de novo.', 'is-erro');
            } else {
                escrever(ja || 'Os valores informados já eram os atuais: nada a ' + verbo + '.');
            }
            if (falhas.length) {
                falhas[0].closest('tr').hidden = false;  // pode estar escondida pela busca
                falhas[0].focus();
            }
        }

        botaoEnviar.addEventListener('click', function () {
            if (enviando) return;
            var fila = naoEnviados();
            var total = fila.length;
            var enviadas = 0;
            var falhas = [];
            if (!total) return;
            enviando = true;
            grade.inert = true;  // nada muda na grade no meio do envio
            botaoEnviar.disabled = botaoCancelar.disabled = true;

            // Uma de cada vez: do gestor, o RH recebe na ordem da grade, com um aviso só.
            function proxima(resultado) {
                if (!fila.length || resultado.parar) {
                    terminar(enviadas, falhas, resultado);
                    return;
                }
                var input = fila.shift();
                escrever((doGestor ? 'Enviando ' : 'Salvando ') + (total - fila.length) + ' de ' + total + '...', 'is-pendente');
                salvar(input).then(function (novo) {
                    if (!novo.ok) falhas.push(input);
                    if (novo.ok && (novo.pendente || !doGestor)) enviadas += 1;
                    proxima(novo);
                });
            }
            proxima({});
        });

        botaoCancelar.addEventListener('click', function () {
            esquecerRascunho();
            naoEnviados().forEach(function (input) {
                if (input.type === 'checkbox') {
                    input.checked = input.dataset.salvo === '1';
                } else {
                    input.value = input.dataset.salvo;
                }
                limparErro(input.closest('td'), input);
            });
            atualizar();
        });

        grade.addEventListener('input', function (evento) {
            var input = evento.target.closest('input[data-campo]');
            if (!input) return;
            esquecerRascunho();
            limparErro(input.closest('td'), input);
            atualizar();
        });

        window.addEventListener('beforeunload', function (evento) {
            if (guardado || (!enviando && !naoEnviados().length)) return;
            evento.preventDefault();
            evento.returnValue = '';
            // Quem escolhe ficar na página não pode continuar com o "Recalculando..." por cima dela.
            setTimeout(function () {
                var overlay = document.getElementById('overlay-carregando');
                if (overlay) overlay.classList.remove('is-open');
            }, 0);
        });

        devolverRascunho();
        atualizar();
        return atualizar;
    }

    function linhaVisivel(linha, passo) {
        var proxima = passo > 0 ? linha.nextElementSibling : linha.previousElementSibling;
        while (proxima && proxima.hidden) {
            proxima = passo > 0 ? proxima.nextElementSibling : proxima.previousElementSibling;
        }
        return proxima;
    }

    grade.addEventListener('keydown', function (evento) {
        var input = evento.target.closest('input[type="text"][data-campo]');
        if (!input) return;
        if (evento.key === 'Escape') {
            input.value = input.dataset.salvo;
            limparErro(input.closest('td'), input);
            atualizarEnvio();
            return;
        }
        var passo = { Enter: 1, ArrowDown: 1, ArrowUp: -1 }[evento.key];
        if (!passo) return;
        evento.preventDefault();
        var destino = linhaVisivel(input.closest('tr'), evento.shiftKey && evento.key === 'Enter' ? -1 : passo);
        var campo = destino && destino.querySelector('input[data-campo="' + input.dataset.campo + '"]');
        if (campo) {
            campo.focus();
            campo.select();
        } else {
            input.blur();  // última linha: sair do campo
        }
    });

    var busca = document.getElementById('busca-folha');
    var soComAvisos = document.getElementById('so-com-avisos');

    // Caixinhas de filtro: data-filtro="x" mostra só as linhas com o atributo data-x.
    var filtros = document.querySelectorAll('input[data-filtro]');

    function filtrar() {
        var termo = busca ? busca.value.trim().toLowerCase() : '';
        var avisos = soComAvisos && soComAvisos.checked;
        var exigidos = Array.prototype.filter.call(filtros, function (filtro) { return filtro.checked; })
            .map(function (filtro) { return 'data-' + filtro.dataset.filtro; });
        grade.querySelectorAll('tbody tr[data-url]').forEach(function (linha) {
            var bate = !termo || linha.dataset.busca.indexOf(termo) !== -1;
            var temTodos = exigidos.every(function (atributo) { return linha.hasAttribute(atributo); });
            linha.hidden = !bate || !temTodos || (avisos && !linha.hasAttribute('data-tem-aviso'));
        });
    }

    if (busca) busca.addEventListener('input', filtrar);
    if (soComAvisos) soComAvisos.addEventListener('change', filtrar);
    filtros.forEach(function (filtro) { filtro.addEventListener('change', filtrar); });
});
