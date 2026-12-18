// Gráficos da tela inicial: barras horizontais desenhadas em HTML/CSS com os
// dados de /dashboard/dados/ (direto do banco, já recortados pelo escopo de quem
// está logado). Cada gráfico tem seus filtros; mudar um refaz só aquele gráfico.
(function () {
    var grade = document.querySelector('.graficos-grid');
    if (!grade) return;
    var url = grade.dataset.url;

    function el(tag, classe, texto) {
        var e = document.createElement(tag);
        if (classe) e.className = classe;
        if (texto !== undefined) e.textContent = texto;
        return e;
    }

    function plural(n, singular, plural_) {
        return n + ' ' + (n === 1 ? singular : plural_);
    }

    // Uma linha: nome do setor, uma ou duas barras e o valor na ponta de cada uma.
    function linha(nome, series, maximo, descricao) {
        var li = el('div', 'barras__linha');
        li.title = descricao;
        li.setAttribute('role', 'row');
        li.setAttribute('aria-label', descricao);
        li.tabIndex = 0;
        li.appendChild(el('span', 'barras__nome', nome));
        var trilha = el('span', 'barras__trilha');
        series.forEach(function (s) {
            var linhaSerie = el('span', 'barras__serie');
            var fundo = el('span', 'barras__fundo');
            var barra = el('span', 'barras__barra barras__barra--' + s.classe);
            barra.style.width = (maximo ? (s.valor / maximo) * 100 : 0) + '%';
            if (s.valor > 0) barra.style.minWidth = '8px';  // valor pequeno continua visível
            fundo.appendChild(barra);
            linhaSerie.appendChild(fundo);
            linhaSerie.appendChild(el('span', 'barras__valor', String(s.valor)));
            trilha.appendChild(linhaSerie);
        });
        li.appendChild(trilha);
        return li;
    }

    function montar(secao, tipo) {
        var filtros = {};
        secao.querySelectorAll('[data-filtro]').forEach(function (f) { filtros[f.dataset.filtro] = f; });
        var barras = secao.querySelector('[data-barras]');
        var resumo = secao.querySelector('[data-resumo]');
        var pedido = 0;

        function parametros() {
            var p = new URLSearchParams({ grafico: tipo });
            Object.keys(filtros).forEach(function (k) {
                if (filtros[k].value !== '') p.set(k, filtros[k].value.trim());
            });
            return p;
        }

        function vazio(texto) {
            barras.replaceChildren(el('p', 'barras__vazio', texto));
        }

        function desenhar(dados) {
            if (tipo === 'movimentacao') {
                // Lista de semestres vem do banco; mantém o escolhido ao refazer.
                var atual = filtros.semestre.value || dados.semestre;
                if (filtros.semestre.options.length !== dados.semestres.length) {
                    filtros.semestre.replaceChildren();
                    dados.semestres.forEach(function (s) {
                        var o = el('option', '', s.rotulo);
                        o.value = s.valor;
                        filtros.semestre.appendChild(o);
                    });
                }
                filtros.semestre.value = atual;
                resumo.textContent = dados.rotulo + ': ' + plural(dados.total_admissoes, 'admissão', 'admissões') +
                    ' · ' + plural(dados.total_demissoes, 'demissão', 'demissões');
                secao.querySelector('[data-legenda]').hidden = filtros.serie.value !== 'ambos';
            } else {
                var total = dados.setores.reduce(function (soma, s) { return soma + s.total; }, 0);
                resumo.textContent = plural(total, 'funcionário ativo', 'funcionários ativos') +
                    ' nos setores exibidos';
            }

            if (!dados.setores.length) return vazio('Nenhum dado para esse filtro.');

            var nodes = [];
            if (tipo === 'movimentacao') {
                var serie = filtros.serie.value;
                var maximo = 0;
                dados.setores.forEach(function (s) {
                    if (serie !== 'demissoes') maximo = Math.max(maximo, s.admissoes);
                    if (serie !== 'admissoes') maximo = Math.max(maximo, s.demissoes);
                });
                dados.setores.forEach(function (s) {
                    var series = [];
                    if (serie !== 'demissoes') series.push({ classe: 'admissoes', valor: s.admissoes });
                    if (serie !== 'admissoes') series.push({ classe: 'demissoes', valor: s.demissoes });
                    nodes.push(linha(s.nome, series, maximo,
                        s.nome + ': ' + plural(s.admissoes, 'admissão', 'admissões') + ', ' + plural(s.demissoes, 'demissão', 'demissões')));
                });
            } else {
                var maior = dados.setores[0].total;
                dados.setores.forEach(function (s) {
                    nodes.push(linha(s.nome, [{ classe: 'ativos', valor: s.total }], maior,
                        s.nome + ': ' + plural(s.total, 'funcionário ativo', 'funcionários ativos')));
                });
            }
            barras.replaceChildren.apply(barras, nodes);
        }

        function carregar() {
            var meu = ++pedido;
            barras.setAttribute('aria-busy', 'true');
            fetch(url + '?' + parametros().toString(), { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
                .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
                .then(function (dados) { if (meu === pedido) desenhar(dados); })
                .catch(function () { if (meu === pedido) vazio('Não foi possível carregar o gráfico. Recarregue a página.'); })
                .then(function () { if (meu === pedido) barras.removeAttribute('aria-busy'); });
        }

        var espera;
        Object.keys(filtros).forEach(function (k) {
            filtros[k].addEventListener(k === 'busca' ? 'input' : 'change', function () {
                clearTimeout(espera);
                espera = setTimeout(carregar, k === 'busca' ? 250 : 0);
            });
        });
        carregar();
    }

    montar(document.getElementById('grafico-setores'), 'funcionarios_por_setor');
    montar(document.getElementById('grafico-movimentacao'), 'movimentacao');
})();
