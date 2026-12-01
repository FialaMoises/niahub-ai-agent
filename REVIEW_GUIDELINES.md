# Convenções de revisão do time

> Edite este arquivo com as regras do SEU time — ele é injetado no prompt da revisão.
> Exemplos abaixo; apague o que não se aplicar.

- Nenhum segredo, token ou connection string hardcoded no código.
- Toda chamada externa (HTTP, banco) precisa de tratamento de erro e timeout.
- Endpoints novos precisam de validação de entrada.
- SQL sempre parametrizado — nunca concatenação de strings.
- Nomes de variáveis e funções em inglês; comentários podem ser em português.
- Mudanças de schema de banco exigem migration no mesmo PR.
- Código novo com lógica não trivial deve vir com teste.
