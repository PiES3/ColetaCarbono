import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from loguru import logger
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.config import (
    CONFIRM_TOKEN_EXPIRE_MINUTES,
    PUBLIC_API_URL,
    RESET_TOKEN_EXPIRE_MINUTES,
)
from src.core.security import (
    bloqueio_da_empresa,
    create_access_token,
    get_password_hash_signature,
    hash_password,
    novo_pedido_liberado_em,
    validate_password_complexity,
    verify_password,
)
from src.models.models import (
    Empresa,
    HistoricoCadastro,
    Prefeitura,
    TokenRedefinicaoSenha,
    UsuarioAdmin,
    UsuarioEmpresa,
)
from src.schemas.enums import StatusVinculo
from src.schemas.schemas import EmpresaCreate, TokenResponse
from src.services.email_service import email_service


def mesmo_email(coluna, email: str | None):
    return func.lower(coluna) == (email or "").strip().lower()


def formatar_prazo(minutos: int) -> str:
    if minutos % 60 == 0:
        horas = minutos // 60
        return f"{horas} hora" if horas == 1 else f"{horas} horas"
    return f"{minutos} minuto" if minutos == 1 else f"{minutos} minutos"


class AuthService:
    def register_company(self, db: Session, dados: EmpresaCreate) -> Empresa:
        """
        Cadastra uma nova empresa vinculada a uma prefeitura existente.
        A empresa nasce com o status AGUARDANDO_VALIDACAO.
        A senha segue a mesma política de complexidade da redefinição.
        """
        validate_password_complexity(dados.senha, rotulo="A senha")

        prefeitura = (
            db.query(Prefeitura).filter(Prefeitura.id == dados.prefeitura_id).first()
        )
        if not prefeitura:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Prefeitura não encontrada.",
            )

        if db.query(Empresa.id).filter(Empresa.cnpj == dados.cnpj).first():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CNPJ já cadastrado.",
            )

        if (
            db.query(UsuarioAdmin.id)
            .filter(mesmo_email(UsuarioAdmin.email, dados.email))
            .first()
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="E-mail já cadastrado para um administrador da prefeitura.",
            )

        if self.email_em_uso(db, dados.email):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="E-mail já cadastrado.",
            )

        nova_empresa = Empresa(
            prefeitura_id=dados.prefeitura_id,
            cnpj=dados.cnpj,
            razao_social=dados.razao_social,
            nome_fantasia=dados.nome_fantasia,
            email=dados.email,
            telefone=dados.telefone,
            endereco=dados.endereco,
            pwd_hash=hash_password(dados.senha),
            empresa_status=StatusVinculo.AGUARDANDO_VALIDACAO,
        )
        db.add(nova_empresa)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CNPJ ou e-mail já cadastrado.",
            ) from None

        self.gerar_token_confirmacao(nova_empresa)
        db.commit()
        db.refresh(nova_empresa)
        return nova_empresa

    def authenticate_user(self, db: Session, email: str, senha: str) -> TokenResponse:
        """
        Autentica a entidade pelo e-mail e senha.
        Diferencia permissões:
        - Prefeitura (UsuarioAdmin): atua como superusuário (user_type = 'PREFEITURA').
        - Empresa: permissões padrão de empresa (user_type = 'EMPRESA').
        """
        admin = (
            db.query(UsuarioAdmin)
            .filter(mesmo_email(UsuarioAdmin.email, email))
            .first()
        )
        if admin and verify_password(senha, admin.senha_hash):
            token_payload = {
                "sub": admin.id,
                "email": admin.email,
                "user_type": "PREFEITURA",
                "is_superuser": True,
                "id_prefeitura": admin.id_prefeitura,
                "pwd_sig": get_password_hash_signature(admin.senha_hash),
            }
            access_token = create_access_token(token_payload)
            return TokenResponse(
                access_token=access_token,
                token_type="bearer",
                user_type="PREFEITURA",
                user_id=admin.id,
                email=admin.email,
                nome=admin.nome,
                prefeitura_id=admin.id_prefeitura,
                prefeitura_nome=admin.prefeitura.nome,
                status_vinculo=None,
            )

        empresa = db.query(Empresa).filter(mesmo_email(Empresa.email, email)).first()
        if empresa and verify_password(senha, empresa.pwd_hash):
            self._barrar_empresa_nao_liberada(empresa)
            token_payload = {
                "sub": empresa.id,
                "email": empresa.email,
                "user_type": "EMPRESA",
                "is_superuser": False,
                "prefeitura_id": empresa.prefeitura_id,
                "status_vinculo": str(empresa.empresa_status),
                "pwd_sig": get_password_hash_signature(empresa.pwd_hash),
            }
            access_token = create_access_token(token_payload)
            nome_empresa = empresa.nome_fantasia or empresa.razao_social
            return TokenResponse(
                access_token=access_token,
                token_type="bearer",
                user_type="EMPRESA",
                user_id=empresa.id,
                email=empresa.email,
                nome=nome_empresa,
                prefeitura_id=empresa.prefeitura_id,
                prefeitura_nome=empresa.prefeitura.nome,
                status_vinculo=empresa.empresa_status,
            )

        user_empresa = (
            db.query(UsuarioEmpresa)
            .filter(mesmo_email(UsuarioEmpresa.email, email))
            .first()
        )
        if user_empresa and verify_password(senha, user_empresa.senha_hash):
            self._barrar_empresa_nao_liberada(user_empresa.empresa)
            token_payload = {
                "sub": user_empresa.id,
                "email": user_empresa.email,
                "user_type": "USUARIO_EMPRESA",
                "is_superuser": False,
                "empresa_id": user_empresa.id_empresa,
                "pwd_sig": get_password_hash_signature(user_empresa.senha_hash),
            }
            access_token = create_access_token(token_payload)
            return TokenResponse(
                access_token=access_token,
                token_type="bearer",
                user_type="USUARIO_EMPRESA",
                user_id=user_empresa.id,
                email=user_empresa.email,
                nome=user_empresa.nome,
                prefeitura_id=user_empresa.empresa.prefeitura_id,
                prefeitura_nome=user_empresa.empresa.prefeitura.nome,
                status_vinculo=user_empresa.empresa.empresa_status,
            )

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais inválidas.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    def request_password_reset(self, db: Session, email: str) -> dict[str, str]:
        """
        Gera um token de redefinição de senha caso o e-mail esteja cadastrado.
        Por motivos de segurança, a mensagem retornada é idêntica tanto para
        e-mails cadastrados quanto para não cadastrados (evita enumeração).
        """
        admin = (
            db.query(UsuarioAdmin)
            .filter(mesmo_email(UsuarioAdmin.email, email))
            .first()
        )
        empresa = db.query(Empresa).filter(mesmo_email(Empresa.email, email)).first()
        user_empresa = (
            db.query(UsuarioEmpresa)
            .filter(mesmo_email(UsuarioEmpresa.email, email))
            .first()
        )

        if admin or empresa or user_empresa:
            validade = formatar_prazo(RESET_TOKEN_EXPIRE_MINUTES)
            db.query(TokenRedefinicaoSenha).filter(
                mesmo_email(TokenRedefinicaoSenha.email, email),
                TokenRedefinicaoSenha.utilizado.is_(False),
            ).update({"utilizado": True})

            token = secrets.token_urlsafe(32)
            agora = datetime.now(UTC)
            expiracao = agora + timedelta(minutes=RESET_TOKEN_EXPIRE_MINUTES)

            token_record = TokenRedefinicaoSenha(
                email=email.strip().lower(),
                token=token,
                expiracao=expiracao,
                utilizado=False,
            )
            db.add(token_record)
            db.commit()

            email_service.enviar(
                destinatario=email,
                assunto="ArClear: código para redefinir sua senha",
                corpo=(
                    "Recebemos um pedido para redefinir a senha da sua conta "
                    "no ArClear.\n\n"
                    f"Código: {token}\n\n"
                    "Copie o código e cole no aplicativo, na tela Recuperar senha. "
                    f"Ele vale por {validade} e só pode "
                    "ser usado uma vez.\n\n"
                    "Se você não pediu a troca, ignore este e-mail. "
                    "Sua senha continua a mesma."
                ),
            )

        return {
            "message": (
                "Se o e-mail estiver cadastrado, enviamos um código para "
                "redefinir a senha."
            )
        }

    def reset_password(
        self, db: Session, token: str, nova_senha: str
    ) -> dict[str, str]:
        """
        Redefine a senha utilizando o token de recuperação.
        Critérios atendidos:
        - Validação de complexidade da nova senha.
        - Validação de expiração e uso único do token.
        - Invalidação de todas as sessões anteriores ativas.
        """
        validate_password_complexity(nova_senha)

        token_record = (
            db.query(TokenRedefinicaoSenha)
            .filter(TokenRedefinicaoSenha.token == token)
            .first()
        )
        if not token_record or token_record.utilizado:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Código inválido ou já utilizado.",
            )

        agora = datetime.now(UTC)
        expiracao = token_record.expiracao
        if expiracao.tzinfo is None:
            expiracao = expiracao.replace(tzinfo=UTC)

        if agora > expiracao:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Código expirado. Peça um novo código na tela Recuperar senha.",
            )

        admin = (
            db.query(UsuarioAdmin)
            .filter(mesmo_email(UsuarioAdmin.email, token_record.email))
            .first()
        )
        empresa = (
            db.query(Empresa)
            .filter(mesmo_email(Empresa.email, token_record.email))
            .first()
        )
        user_empresa = (
            db.query(UsuarioEmpresa)
            .filter(mesmo_email(UsuarioEmpresa.email, token_record.email))
            .first()
        )

        if not (admin or empresa or user_empresa):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Usuário associado a este código não foi encontrado.",
            )

        novo_hash = hash_password(nova_senha)
        if admin:
            admin.senha_hash = novo_hash
        if empresa:
            empresa.pwd_hash = novo_hash
        if user_empresa:
            user_empresa.senha_hash = novo_hash

        token_record.utilizado = True
        db.query(TokenRedefinicaoSenha).filter(
            mesmo_email(TokenRedefinicaoSenha.email, token_record.email),
            TokenRedefinicaoSenha.utilizado.is_(False),
        ).update({"utilizado": True})

        db.commit()

        logger.info(
            f"[AuthService] Senha redefinida para {token_record.email}. "
            "Sessões anteriores invalidadas."
        )

        return {
            "message": (
                "Senha redefinida com sucesso. Todas as sessões ativas foram "
                "encerradas. Faça login com a nova senha."
            )
        }

    def confirm_email(self, db: Session, token: str) -> dict[str, str]:
        """
        Confirma o e-mail da empresa pelo token enviado no cadastro.
        Depois disso, o cadastro entra na fila de aprovação do gestor.
        """
        empresa = (
            db.query(Empresa).filter(Empresa.token_confirmacao_email == token).first()
        )
        if not empresa:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Link de confirmação inválido ou já utilizado.",
            )

        expiracao = empresa.token_expiracao
        if expiracao and expiracao.tzinfo is None:
            expiracao = expiracao.replace(tzinfo=UTC)
        if not expiracao or datetime.now(UTC) > expiracao:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Link de confirmação expirado. Peça um novo no aplicativo.",
            )

        if empresa.email_pendente:
            return self._aplicar_troca_de_email(db, empresa)

        empresa.email_confirmado = True
        empresa.token_confirmacao_email = None
        empresa.token_expiracao = None
        db.commit()

        return {
            "message": (
                "E-mail confirmado. Agora a prefeitura vai analisar seu cadastro."
            )
        }

    def resend_confirmation(self, db: Session, email: str) -> dict[str, str]:
        """
        Gera um novo token de confirmação de e-mail, seja do cadastro ou de uma
        troca de e-mail pendente.
        A mensagem é sempre a mesma, para não revelar quais e-mails têm cadastro.
        """
        empresa = (
            db.query(Empresa)
            .filter(
                or_(
                    mesmo_email(Empresa.email, email),
                    mesmo_email(Empresa.email_pendente, email),
                )
            )
            .first()
        )
        if empresa and (empresa.email_pendente or "").lower() == email.lower():
            self.gerar_token_confirmacao(empresa, destino=email)
            db.commit()
        elif (
            empresa
            and not empresa.email_confirmado
            and empresa.empresa_status == StatusVinculo.AGUARDANDO_VALIDACAO
        ):
            self.gerar_token_confirmacao(empresa)
            db.commit()

        return {
            "message": (
                "Se houver um cadastro aguardando confirmação, enviamos um novo link."
            )
        }

    def email_em_uso(
        self, db: Session, email: str, ignorar_empresa_id: str | None = None
    ) -> bool:
        empresas = db.query(Empresa).filter(
            or_(
                mesmo_email(Empresa.email, email),
                mesmo_email(Empresa.email_pendente, email),
            )
        )
        if ignorar_empresa_id:
            empresas = empresas.filter(Empresa.id != ignorar_empresa_id)

        admin = db.query(UsuarioAdmin).filter(mesmo_email(UsuarioAdmin.email, email))
        usuario = db.query(UsuarioEmpresa).filter(
            mesmo_email(UsuarioEmpresa.email, email)
        )
        return any(q.first() is not None for q in (empresas, admin, usuario))

    def gerar_token_confirmacao(
        self, empresa: Empresa, destino: str | None = None
    ) -> None:
        empresa.token_confirmacao_email = secrets.token_urlsafe(32)
        empresa.token_expiracao = datetime.now(UTC) + timedelta(
            minutes=CONFIRM_TOKEN_EXPIRE_MINUTES
        )

        link = (
            f"{PUBLIC_API_URL}/auth/confirm-email"
            f"?token={empresa.token_confirmacao_email}"
        )
        prazo = formatar_prazo(CONFIRM_TOKEN_EXPIRE_MINUTES)

        if destino:
            assunto = "ArClear: confirme o novo e-mail da sua empresa"
            pedido = (
                "Recebemos um pedido para usar este endereço como o novo e-mail "
                "da sua empresa no ArClear. Para confirmar, abra o link abaixo:"
            )
            depois = "Até a confirmação, o login continua com o e-mail anterior."
        else:
            assunto = "ArClear: confirme seu e-mail"
            pedido = (
                "Para confirmar o e-mail do cadastro da sua empresa no ArClear, "
                "abra o link abaixo:"
            )
            depois = "Depois da confirmação, a prefeitura analisa o seu cadastro."

        email_service.enviar(
            destinatario=destino or empresa.email,
            assunto=assunto,
            corpo=f"{pedido}\n\n{link}\n\nO link vale por {prazo}. {depois}",
        )

    def _aplicar_troca_de_email(self, db: Session, empresa: Empresa) -> dict[str, str]:
        novo_email = empresa.email_pendente
        if self.email_em_uso(db, novo_email, ignorar_empresa_id=empresa.id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Este e-mail passou a ser usado por outra conta. "
                    "Solicite a troca novamente."
                ),
            )

        db.add(
            HistoricoCadastro(
                empresa_id=empresa.id,
                autor_id=empresa.id,
                autor_nome=empresa.nome_fantasia or empresa.razao_social,
                campo="email",
                valor_anterior=empresa.email,
                valor_novo=novo_email,
            )
        )
        empresa.email = novo_email
        empresa.email_pendente = None
        empresa.email_confirmado = True
        empresa.token_confirmacao_email = None
        empresa.token_expiracao = None
        db.commit()

        return {"message": "E-mail atualizado. Use o novo e-mail para entrar."}

    def solicitar_novo_vinculo(
        self, db: Session, email: str, senha: str
    ) -> dict[str, str]:
        """
        Devolve para análise da prefeitura o cadastro de uma empresa recusada,
        depois do prazo contado a partir da recusa.
        """
        empresa = db.query(Empresa).filter(mesmo_email(Empresa.email, email)).first()
        if not empresa or not verify_password(senha, empresa.pwd_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Credenciais inválidas.",
            )

        if empresa.empresa_status != StatusVinculo.RECUSADA:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Só uma empresa com o vínculo recusado pode pedir nova análise.",
            )

        liberado_em = novo_pedido_liberado_em(empresa)
        if datetime.now(UTC) < liberado_em:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Você poderá pedir uma nova análise a partir de "
                    f"{liberado_em:%d/%m/%Y}."
                ),
            )

        nome_empresa = empresa.nome_fantasia or empresa.razao_social
        db.add(
            HistoricoCadastro(
                empresa_id=empresa.id,
                autor_id=empresa.id,
                autor_nome=nome_empresa,
                campo="empresa_status",
                valor_anterior=StatusVinculo.RECUSADA.value,
                valor_novo=StatusVinculo.AGUARDANDO_VALIDACAO.value,
            )
        )
        empresa.empresa_status = StatusVinculo.AGUARDANDO_VALIDACAO
        empresa.motivo_recusa = None
        empresa.data_recusa = None
        db.commit()

        prefeitura = f"Prefeitura de {empresa.prefeitura.nome}"
        email_service.enviar(
            destinatario=empresa.email,
            assunto="ArClear: pedido de nova análise enviado",
            corpo=(
                f"A {prefeitura} recebeu o pedido de nova análise do vínculo da "
                f"empresa {empresa.razao_social}. Avisaremos por e-mail quando "
                "houver uma resposta."
            ),
        )

        return {
            "message": (
                f"Pedido enviado. A {prefeitura} vai analisar o cadastro de novo. "
                "Avisaremos por e-mail."
            )
        }

    def _barrar_empresa_nao_liberada(self, empresa: Empresa) -> None:
        bloqueio = bloqueio_da_empresa(empresa)
        if bloqueio:
            codigo, mensagem = bloqueio
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"codigo": codigo, "mensagem": mensagem},
            )


auth_service = AuthService()
