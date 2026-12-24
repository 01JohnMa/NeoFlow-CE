from pydantic import BaseModel


class RenameRequest(BaseModel):
    display_name: str
