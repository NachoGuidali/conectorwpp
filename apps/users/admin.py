from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from .models import HorarioAgente, User

class HorarioAgenteInline(admin.TabularInline):
    model = HorarioAgente
    extra = 0


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    inlines = [HorarioAgenteInline]
    list_display = ('username', 'email', 'get_full_name', 'rol', 'is_active')
    list_filter = ('rol', 'is_active')
    fieldsets = UserAdmin.fieldsets + (
        ('SPwap', {'fields': ('rol', 'avatar', 'telefono')}),
    )
