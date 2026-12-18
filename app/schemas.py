from pydantic import BaseModel, Field


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    full_name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=6, max_length=128)
    practice_name: str | None = Field(default=None, max_length=255)


class LoginRequest(BaseModel):
    email: str
    password: str


class CreateFirmRequest(BaseModel):
    name: str = Field(min_length=2, max_length=255)


class CreateWorkspaceRequest(BaseModel):
    name: str = Field(min_length=2, max_length=255)


class AssignFirmMemberRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    full_name: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, min_length=6, max_length=128)
    role: str = Field(pattern="^(owner|admin|accountant|client_user)$")


class AssignWorkspaceMemberRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    role: str | None = Field(default=None, pattern="^(owner|admin|accountant|client_user)$")


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    document_id: int | None = None
