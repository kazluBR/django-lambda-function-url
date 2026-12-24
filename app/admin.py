from django.contrib import admin

from .models import Category


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ["name", "created", "modified", "image_tag"]
    search_fields = ["name", "description"]
    list_filter = ["created", "modified"]
    readonly_fields = ["image_tag", "created", "modified"]
